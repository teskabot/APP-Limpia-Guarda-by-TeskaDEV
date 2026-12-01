#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Limpia&Guarda · TESKADEV
1) ANALIZA qué ocupa espacio y recomienda qué borrar o mandar al Vault.
2) VAULT: copia al disco externo, verifica byte a byte (SHA-256) y recién ahí borra.
"Construyo lo que ofrezco."
"""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import teska_tokens as T

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except ImportError:  # permite usar el motor sin GUI (tests, scripts)
    tk = None

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"

APP_NAME = "Limpia&Guarda"
VERSION = "1.1.1"
CHUNK = 8 * 1024 * 1024
TMP_SUFFIX = ".lgpart"
LOG_DIR = "_limpiaguarda_logs"
CONFIG_PATH = Path.home() / ".limpia_guarda.json"
DELETE_LOG_DIR = Path.home() / "LimpiaGuarda_logs"
AUTO_LOG = DELETE_LOG_DIR / "programado.log"
TASK_FOLDER = "LimpiaGuarda"
# nombres de cuando la app se llamaba Teska Vault: se siguen reconociendo y se migran
LEGACY_TMP_SUFFIX = ".vaultpart"
LEGACY_LOG_DIR = "_vault_logs"
LEGACY_CONFIG_PATH = Path.home() / ".teska_vault.json"
LEGACY_DELETE_LOG_DIR = Path.home() / "TeskaVault_logs"
MODE_BACKUP = "backup"
MODE_MOVE = "move"
DAY = 86400
SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", LOG_DIR, LEGACY_LOG_DIR, "$Recycle.Bin",
             # carpetas internas de macOS (también aparecen en discos externos usados en una Mac)
             ".Trash", ".Trashes", ".Spotlight-V100", ".fseventsd", ".DocumentRevisions-V100", ".TemporaryItems"}
# Mac: rutas que no se recorren al analizar "/" (otros discos, el volumen de datos repetido, dispositivos)
SKIP_ABS = {"/System/Volumes", "/Volumes", "/dev", "/net", "/home", "/cores",
            # Google Drive, Dropbox, OneDrive: listarlas puede quedar esperando a internet y nunca se recomiendan
            str(Path.home() / "Library" / "CloudStorage")} if IS_MAC else set()
MAC_TRASH = Path.home() / ".Trash"
AGE_OPTIONS = [("todo", 0), ("+1 mes", 30), ("+3 meses", 90), ("+6 meses", 180), ("+1 año", 365), ("+2 años", 730)]
BIN_PATH = "::papelera::"

# atributos de archivo de Windows
FILE_ATTRIBUTE_REPARSE_POINT = 0x400        # junctions / symlinks
CLOUD_MASK = 0x1000 | 0x40000 | 0x400000     # offline / recall (OneDrive "solo en la nube")
SF_DATALESS = 0x40000000                     # Mac: archivo de iCloud/OneDrive que está solo en la nube


class Cancelled(Exception):
    pass


class VerifyError(Exception):
    pass


# ───────────────────────────── utilidades ─────────────────────────────

def human(n: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while abs(n) >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.0f} {units[i]}" if i == 0 else f"{n:.2f} {units[i]}"


def age_txt(mtime: float, now: float | None = None) -> str:
    d = max(0.0, ((now or time.time()) - mtime) / DAY)
    if d < 1:
        return "hoy"
    if d < 30:
        return f"{int(d)} día{'s' if int(d) != 1 else ''}"
    if d < 365:
        m = int(d // 30)
        return f"{m} mes{'es' if m != 1 else ''}"
    a = d / 365
    return f"{a:.1f} años".replace(".0 ", " ")


def hash_file(path, cancel=None, on_chunk=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            h.update(chunk)
            if on_chunk is not None:
                on_chunk(len(chunk))
    return h.hexdigest()


def partial_hash(path, size, part=64 * 1024) -> str:
    """Hash rápido: principio + final del archivo. Filtra candidatos a duplicado."""
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(part))
        if size > 2 * part:
            f.seek(-part, os.SEEK_END)
            h.update(f.read(part))
    return h.hexdigest()


def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def is_inside(child, parent) -> bool:
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


def same_device(a, b) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def _base_name(src: Path) -> str:
    if src.name:
        return src.name
    d = src.drive.strip(":\\/") or "raiz"
    return f"disco_{d}"


def vault_base(src: Path, full_path: bool) -> Path:
    """Dónde cae un origen dentro del Vault: solo su nombre, o la ruta completa (C/Users/...)."""
    if not full_path:
        return Path(_base_name(src))
    a = Path(os.path.abspath(src))
    drive = (a.drive.strip(":\\/") or "raiz").replace("\\", "_").replace("/", "_")
    return Path(drive, *a.parts[1:])


def _sysdirs():
    if IS_MAC:
        return ["/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/private", "/opt"]
    return [os.environ.get(k) for k in ("WINDIR", "SYSTEMROOT", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA")]


def cloud_dirs():
    """Carpetas sincronizadas con la nube: borrar ahí borra también en la nube."""
    if IS_MAC:
        h = Path.home()
        return [str(h / "Library" / "Mobile Documents"), str(h / "Library" / "CloudStorage")]
    return [os.environ.get(k) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]


def volume_of(p) -> str:
    """El disco donde está p: 'C:' en Windows, el punto de montaje ('/' o '/Volumes/HDD') en Mac/Linux."""
    a = os.path.abspath(str(p))
    if IS_WIN:
        return os.path.splitdrive(a)[0].upper() or os.sep
    while not os.path.ismount(a):
        parent = os.path.dirname(a)
        if parent == a:
            break
        a = parent
    return a


def volume_label(vol) -> str:
    if IS_WIN:
        return vol + "\\"
    if vol == os.sep:
        return "Macintosh HD" if IS_MAC else "/"
    return os.path.basename(vol)


def is_disk_root(p) -> bool:
    a = os.path.abspath(str(p))
    return Path(a).parent == Path(a) or os.path.ismount(a)


# ───────────────────────────── motor: VAULT ─────────────────────────────

def scan(sources, cancel=None, min_age_days=0, full_path=False, now=None):
    """
    Devuelve (archivos[(src, rel, size)], carpetas[rel], total_bytes, errores[(ruta, msg)], salteados_recientes).
    Con min_age_days > 0 solo entran archivos cuya última modificación es más vieja que eso.
    """
    files, dirs, errors, total, recent = [], [], [], 0, 0
    cutoff = (now or time.time()) - min_age_days * DAY if min_age_days else None

    def onerror(e):
        errors.append((getattr(e, "filename", "?"), str(e)))

    for s in sources:
        s = Path(s)
        if not s.exists():
            errors.append((str(s), "no existe"))
            continue
        base = vault_base(s, full_path)
        entries = []
        if s.is_file():
            entries.append((s, base))
        else:
            for root, dnames, fnames in os.walk(s, onerror=onerror):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                r = Path(root)
                dnames[:] = [d for d in dnames
                             if d not in SKIP_DIRS and not os.path.islink(os.path.join(root, d))]
                if cutoff is None:  # sin filtro replico también carpetas vacías
                    dirs.append(base / r.relative_to(s))
                for n in fnames:
                    p = r / n
                    if n.endswith((TMP_SUFFIX, LEGACY_TMP_SUFFIX)) or p.is_symlink():
                        continue
                    entries.append((p, base / p.relative_to(s)))
        for p, rel in entries:
            try:
                st = p.stat()
            except OSError as e:
                errors.append((str(p), str(e)))
                continue
            if cutoff is not None and st.st_mtime > cutoff:
                recent += 1
                continue
            files.append((p, rel, st.st_size))
            total += st.st_size
    return files, dirs, total, errors, recent


def preflight(sources, dest, mode):
    """Chequeos antes de tocar nada. Devuelve (errores, avisos)."""
    errors, warnings = [], []
    if not dest:
        return ["Elegí el disco o carpeta destino."], []
    d = Path(dest)
    if not d.is_dir():
        return [f"El destino no existe o no está conectado:\n{dest}"], []
    if not sources:
        return ["Agregá al menos una carpeta o archivo de origen."], []
    onedrive = cloud_dirs()
    cloud_name = "iCloud/la nube" if IS_MAC else "OneDrive"
    for s in sources:
        sp = Path(s)
        if is_inside(d, sp):
            errors.append(f"El destino está adentro del origen:\n{s}")
        elif is_inside(sp, d):
            errors.append(f"Ese origen ya está adentro del destino en el HDD:\n{s}")
        if mode == MODE_MOVE:
            if sp.is_dir() and is_disk_root(sp):
                errors.append(f"No muevo un disco entero ({s}). Elegí carpetas.")
            if any(sd and is_inside(sp, sd) for sd in _sysdirs()):
                errors.append(f"Eso es una carpeta del sistema, no la muevo:\n{s}")
            if same_device(sp, d):
                warnings.append(f"Está en el MISMO disco que el destino, moverlo no libera espacio:\n{s}")
            if any(o and is_inside(sp, o) for o in onedrive):
                warnings.append(f"Está dentro de {cloud_name}: borrarlo acá lo borra también de la nube:\n{s}")
    return errors, warnings


def remove_file(p):
    try:
        os.remove(p)
    except PermissionError:
        os.chmod(p, stat.S_IWRITE)  # archivos de solo lectura en Windows
        os.remove(p)


def _variants(dst: Path):
    yield dst
    i = 2
    while True:
        yield dst.with_name(f"{dst.stem} (guardado {i}){dst.suffix}")
        i += 1


def _legacy_variants(dst: Path):
    """Nombres que usaba Teska Vault: 'nombre (vault 2).ext'. Solo para reconocer copias ya hechas."""
    i = 2
    while True:
        cand = dst.with_name(f"{dst.stem} (vault {i}){dst.suffix}")
        if not cand.exists():
            return
        yield cand
        i += 1


def copy_and_verify(src: Path, dst: Path, cancel, on_bytes=lambda n: None):
    """
    Copia src -> dst y verifica SHA-256 releyendo la copia del disco.
    Si ya existe una copia idéntica, no copia nada. Si existe una distinta,
    usa 'nombre (guardado 2).ext' en vez de pisarla.
    Devuelve (estado, destino_final, sha256). estado = 'copied' | 'already'.
    """
    size = src.stat().st_size
    src_hash = None
    target = None
    for cand in _legacy_variants(dst):
        if cand.is_file() and cand.stat().st_size == size:
            if src_hash is None:
                src_hash = hash_file(src, cancel)
            if hash_file(cand, cancel) == src_hash:
                on_bytes(size)
                return "already", cand, src_hash
    for cand in _variants(dst):
        if not cand.exists():
            target = cand
            break
        if cand.is_file() and cand.stat().st_size == size:
            if src_hash is None:
                src_hash = hash_file(src, cancel)
            if hash_file(cand, cancel) == src_hash:
                on_bytes(size)
                return "already", cand, src_hash

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + TMP_SUFFIX)
    h = hashlib.sha256()
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while True:
                chunk = fi.read(CHUNK)
                if not chunk:
                    break
                if cancel.is_set():
                    raise Cancelled()
                h.update(chunk)
                fo.write(chunk)
                on_bytes(len(chunk))
            fo.flush()
            os.fsync(fo.fileno())
        src_hash = h.hexdigest()
        if hash_file(tmp, cancel) != src_hash:
            raise VerifyError("la copia no coincide con el original")
        shutil.copystat(src, tmp)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return "copied", target, src_hash


def prune_empty_dirs(sources):
    for s in sources:
        s = Path(s)
        if not s.is_dir():
            continue
        for root, _dirs, files in os.walk(s, topdown=False):
            try:
                if files == [".DS_Store"]:  # Mac: el Finder deja este archivo en cada carpeta que abrís
                    os.remove(os.path.join(root, ".DS_Store"))
                os.rmdir(root)
            except OSError:
                pass  # no está vacía: quedó algo sin mover, se queda


def run_job(sources, dest, mode, cancel, emit=None, min_age_days=0, full_path=False):
    """Motor principal del Vault. emit(tipo, *datos) informa a la GUI."""
    emit = emit or (lambda *a: None)
    dest = Path(dest)
    stats = dict(total_files=0, total_bytes=0, done_bytes=0, copied=0, already=0,
                 deleted=0, freed=0, skipped=0, errors=0, recent=0,
                 cancelled=False, aborted=False, log_path="")
    try:
        emit("log", "info", f"Escaneando {len(sources)} origen(es)…")
        files, dirs, total, scan_errors, recent = scan(sources, cancel, min_age_days, full_path)
        stats.update(total_files=len(files), total_bytes=total, recent=recent)
        msg = f"{len(files)} archivos · {human(total)}"
        if min_age_days:
            msg += f" · filtro +{min_age_days} días: salteo {recent} recientes"
        emit("log", "info", msg)

        needed = 0
        for _src, rel, size in files:
            d = dest / rel
            try:
                if d.is_file() and d.stat().st_size == size:
                    continue
            except OSError:
                pass
            needed += size
        free = shutil.disk_usage(dest).free
        if needed > free:
            emit("log", "err", f"No entra: hacen falta {human(needed)} y el destino tiene {human(free)} libres.")
            stats["aborted"] = True
            return stats

        log_dir = dest / LOG_DIR
        log_dir.mkdir(exist_ok=True)
        log_path = log_dir / f"{datetime.now():%Y-%m-%d_%H%M%S}_{mode}.log"
        stats["log_path"] = str(log_path)

        for rel in dirs:  # replica también las carpetas vacías
            (dest / rel).mkdir(parents=True, exist_ok=True)

        with open(log_path, "w", encoding="utf-8") as log:
            log.write(f"# {APP_NAME} {VERSION} · modo {mode} · filtro {min_age_days} días · "
                      f"{datetime.now().isoformat(timespec='seconds')}\n")
            log.write(f"# destino: {dest}\n# estado\tsha256\torigen\tdestino\n")

            def record(status, src, dst="", digest=""):
                log.write(f"{status}\t{digest}\t{src}\t{dst}\n")
                log.flush()

            for path, err in scan_errors:
                stats["errors"] += 1
                emit("log", "err", f"No pude leer {path}: {err}")
                record("ERROR_LECTURA", path, "", err)

            t0 = time.time()
            last = 0.0

            def on_bytes(n):
                nonlocal last
                stats["done_bytes"] += n
                now = time.time()
                if now - last > 0.15:
                    last = now
                    emit("progress", dict(stats), now - t0)

            for i, (src, rel, size) in enumerate(files, 1):
                if cancel.is_set():
                    raise Cancelled()
                base_done = stats["done_bytes"]
                emit("current", f"[{i}/{len(files)}] {rel}")
                try:
                    before = src.stat()
                    status, final, digest = copy_and_verify(src, dest / rel, cancel, on_bytes)
                    if status == "already":
                        stats["already"] += 1
                        record("YA_ESTABA", src, final, digest)
                    else:
                        stats["copied"] += 1
                        record("COPIADO_OK", src, final, digest)
                        if final != dest / rel:
                            emit("log", "warn", f"Ya había otro '{rel.name}' distinto, guardado como '{final.name}'")
                    if mode == MODE_MOVE:
                        after = src.stat()
                        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                            stats["skipped"] += 1
                            emit("log", "warn", f"Cambió mientras lo copiaba, NO lo borro: {src}")
                            record("CAMBIO_NO_BORRADO", src, final, digest)
                        else:
                            remove_file(src)
                            stats["deleted"] += 1
                            stats["freed"] += size
                            record("BORRADO", src, final, digest)
                except Cancelled:
                    raise
                except VerifyError as e:
                    stats["errors"] += 1
                    emit("log", "err", f"FALLÓ LA VERIFICACIÓN, original intacto: {src} ({e})")
                    record("VERIFICACION_FALLIDA", src, dest / rel)
                except Exception as e:  # noqa: BLE001
                    stats["errors"] += 1
                    emit("log", "err", f"Error con {src}: {e}")
                    record("ERROR", src, dest / rel, str(e))
                finally:
                    stats["done_bytes"] = base_done + size
                emit("progress", dict(stats), time.time() - t0)

            if mode == MODE_MOVE:
                prune_empty_dirs(sources)
    except Cancelled:
        stats["cancelled"] = True
        emit("log", "warn", "Cancelado. Lo que ya estaba verificado quedó bien; el resto no se tocó.")
    except Exception as e:  # noqa: BLE001
        stats["errors"] += 1
        emit("log", "err", f"Error general: {e}")
    finally:
        emit("done", dict(stats))
    return stats


# ───────────────────────────── motor: ANÁLISIS ─────────────────────────────

# proyectos de audio / video: la carpeta que los contiene se trata como una unidad
DAW_EXT = {".als", ".flp", ".rpp", ".ptx", ".ptf", ".cpr", ".song", ".bwproject", ".reason", ".aup3", ".aup",
           ".sesx", ".npr", ".dawproject", ".prproj", ".aep", ".drp", ".veg",
           ".logicx", ".band", ".fcpbundle", ".imovielibrary"}  # Mac: Logic, GarageBand, Final Cut, iMovie
MEDIA_EXT = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".m4a", ".ogg",
             ".mp4", ".mov", ".mkv", ".avi", ".mxf", ".m4v", ".webm", ".mts", ".m2ts", ".braw", ".r3d",
             ".cr2", ".cr3", ".nef", ".arw", ".dng", ".raf", ".orf", ".rw2", ".psd", ".psb", ".tif", ".tiff"}
INSTALLER_EXT = {".exe", ".msi", ".msix", ".msixbundle", ".appx", ".dmg", ".pkg", ".iso", ".img"}
ARCHIVE_EXT = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".xz", ".bz2"}

# caches de proyectos: se borran sin culpa, se regeneran solas
CACHE_DIRS = {"__pycache__": "cache de Python, se regenera sola",
              ".pytest_cache": "cache de pytest", ".mypy_cache": "cache de mypy", ".ruff_cache": "cache de ruff",
              ".parcel-cache": "cache de Parcel", ".next": "build de Next.js (npm run build/dev)",
              ".nuxt": "build de Nuxt", ".turbo": "cache de Turborepo", ".svelte-kit": "build de SvelteKit",
              ".angular": "cache de Angular", ".vite": "cache de Vite"}
# dependencias: solo si el proyecto tiene manifiesto (o sea, se reinstalan) y está quieto
DEP_DIRS = {"node_modules": (("package.json",), "npm install"),
            ".venv": (("requirements.txt", "pyproject.toml", "Pipfile", "setup.py"), "pip install -r requirements.txt"),
            "venv": (("requirements.txt", "pyproject.toml", "Pipfile", "setup.py"), "pip install -r requirements.txt")}
# se cuentan para el tamaño pero NUNCA se recomiendan (romperías programas)
COUNT_ONLY_DIRS = {"AppData", "Program Files", "Program Files (x86)", "ProgramData", "Windows", ".git",
                   "site-packages", "Library", ".vscode", ".cursor", "$WinREAgent", "Windows.old",
                   "Applications", "System"}
# Mac: "paquetes" que el Finder muestra como un solo archivo. Sacarles algo de adentro los rompe
# (por ejemplo, la biblioteca de Fotos), así que se cuentan pero nunca se recomiendan.
COUNT_ONLY_EXT = {".app", ".photoslibrary", ".photolibrary", ".musiclibrary", ".tvlibrary", ".aplibrary",
                  ".migratedphotolibrary", ".framework", ".bundle", ".plugin", ".component", ".vst", ".vst3",
                  ".kext", ".xcarchive"}
BIN_NAME = "Papelera" if not IS_WIN else "Papelera de reciclaje"

REC_DEFS = [
    ("bin", BIN_NAME, "seguro", "empty_bin",
     "Ya lo tiraste, pero sigue ocupando lugar hasta que la vacíes."),
    ("temp", "Archivos temporales (+1 día)", "seguro", "delete",
     "Restos que dejan instaladores y programas. Lo que esté en uso no se puede borrar y se saltea solo."),
    ("cache", "Caches de desarrollo", "seguro", "delete",
     "Caches de npm/pip/Python/frameworks. Se regeneran solas la próxima vez que las necesites "
     "(cerrá Cursor/VS Code antes si están en la lista)."),
    ("deps", "Dependencias de proyectos quietos (+30 días)", "seguro", "delete",
     "node_modules y entornos virtuales de proyectos que no tocás hace rato. Tienen package.json / "
     "requirements, así que se reinstalan con un comando cuando vuelvas al proyecto."),
    ("installers", "Instaladores e ISOs en Descargas (+30 días)", "seguro", "delete",
     "El programa ya está instalado (o ya fue). Si algún día lo necesitás, se baja de nuevo."),
    ("archives", "Comprimidos viejos en Descargas (+30 días)", "revisar", "delete",
     "ZIP/RAR que probablemente ya descomprimiste. Revisá que no sea lo único que tenés de eso."),
    ("dups", "Duplicados exactos (mismo SHA-256)", "revisar", "delete",
     "Copias idénticas byte a byte. Se conserva siempre una (la más vieja) y nunca se proponen copias "
     "que estén dentro de proyectos de DAW/video, para no romper referencias de samples."),
    ("projects", "Proyectos de audio/video sin tocar (+6 meses)", "vault", "vault",
     "Carpetas con .als/.flp/.rpp/.prproj/etc. que no cambiaron hace más de 6 meses. Guardalas ENTERAS en "
     "el HDD así no se rompen las referencias a samples y renders."),
    ("media", "Media pesada sin tocar (+6 meses)", "vault", "vault",
     "WAV, video y RAW de 20 MB o más, fuera de proyectos. Al HDD: libera espacio sin perder nada."),
]
BADGE = {"seguro": "[SEGURO] ", "revisar": "[REVISAR]", "vault": "[→ HDD]  "}


@dataclass
class Item:
    path: str
    size: int
    note: str = ""
    mtime: float = 0.0   # último uso conocido (para las caches)
    ref: str = ""        # duplicados: la copia que se conserva


def same_folder(a, b) -> bool:
    return _norm(os.path.dirname(a)) == _norm(os.path.dirname(b))


def dup_where(path, ref) -> str:
    """Dónde está el duplicado respecto del original que se conserva."""
    if same_folder(path, ref):
        return f"misma carpeta que el original «{os.path.basename(ref)}»"
    return f"original en otra carpeta: {ref}"


class MapNode:
    """Bloque del mapa visual. kind: dir | file | rest (lo chico, junto)."""
    __slots__ = ("path", "name", "size", "kind", "kids")

    def __init__(self, path, name, size, kind, kids=None):
        self.path, self.name, self.size, self.kind = path, name, size, kind
        self.kids = kids or []


def prune_tree(node, gone) -> int:
    """Saca del mapa las rutas borradas (gone = rutas normalizadas). Devuelve los bytes que sacó."""
    if node is None or not node.kids:
        return 0
    removed, keep = 0, []
    for k in node.kids:
        if k.kind != "rest" and k.path and _norm(k.path) in gone:
            removed += k.size
            continue
        removed += prune_tree(k, gone)
        keep.append(k)
    node.kids = keep
    node.size = max(0, node.size - removed)
    return removed


@dataclass
class Rec:
    key: str
    title: str
    safety: str     # seguro | revisar | vault
    action: str     # delete | vault | empty_bin
    why: str
    items: list = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(i.size for i in self.items)


@dataclass
class Report:
    root: str
    total: int = 0
    n_files: int = 0
    n_dirs: int = 0
    cloud: int = 0
    errors: int = 0
    elapsed: float = 0.0
    top_files: list = field(default_factory=list)   # (size, mtime, path, es_de_sistema)
    top_dirs: list = field(default_factory=list)    # (path, size, [(path, size)])
    recs: list = field(default_factory=list)
    tree: MapNode | None = None                     # para el mapa visual
    created: float = 0.0
    dups_partial: bool = False                      # la búsqueda de duplicados llegó al tope de tiempo
    skipped_mounts: list = field(default_factory=list)   # otros discos montados adentro, no recorridos

    def by_safety(self, safety) -> int:
        return sum(r.size for r in self.recs if r.safety == safety)


def default_temp_dirs():
    if IS_MAC:  # la carpeta temporal de tu usuario (/private/var/folders/…/T)
        t = os.environ.get("TMPDIR")
        return [os.path.realpath(t)] if t and os.path.isdir(t) else []
    if not IS_WIN:
        return []
    out = []
    for p in (os.environ.get("TEMP"), os.environ.get("TMP"),
              os.path.join(os.environ.get("LOCALAPPDATA", ""), "Temp")):
        if p and os.path.isdir(p) and _norm(p) not in {_norm(x) for x in out}:
            out.append(p)
    return out


def default_cache_dirs():
    out = []
    if sys.platform.startswith("win"):
        la, ra = os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")
        cand = [(os.path.join(la, "npm-cache"), "cache de npm, se rearma sola"),
                (os.path.join(ra, "npm-cache"), "cache de npm, se rearma sola"),
                (os.path.join(la, "pip", "Cache"), "cache de pip, se rearma sola"),
                (os.path.join(la, "Yarn", "Cache"), "cache de Yarn, se rearma sola"),
                (os.path.join(ra, "Code", "Cache"), "cache de VS Code (cerralo antes)"),
                (os.path.join(ra, "Code", "CachedData"), "versiones viejas de VS Code (cerralo antes)"),
                (os.path.join(ra, "Cursor", "Cache"), "cache de Cursor (cerralo antes)"),
                (os.path.join(ra, "Cursor", "CachedData"), "versiones viejas de Cursor (cerralo antes)")]
    elif IS_MAC:
        h = Path.home()
        lc, sup = h / "Library" / "Caches", h / "Library" / "Application Support"
        cand = [(str(lc / "pip"), "cache de pip, se rearma sola"),
                (str(h / ".npm" / "_cacache"), "cache de npm, se rearma sola"),
                (str(lc / "Yarn"), "cache de Yarn, se rearma sola"),
                (str(lc / "Homebrew"), "descargas viejas de Homebrew, se rearma sola"),
                (str(sup / "Code" / "Cache"), "cache de VS Code (cerralo antes)"),
                (str(sup / "Code" / "CachedData"), "versiones viejas de VS Code (cerralo antes)"),
                (str(sup / "Cursor" / "Cache"), "cache de Cursor (cerralo antes)"),
                (str(sup / "Cursor" / "CachedData"), "versiones viejas de Cursor (cerralo antes)")]
    else:
        h = Path.home()
        cand = [(str(h / ".cache" / "pip"), "cache de pip"), (str(h / ".npm" / "_cacache"), "cache de npm")]
    return [(p, n) for p, n in cand if os.path.isdir(p)]


def _recycle_struct():
    import ctypes
    from ctypes import wintypes

    class SHQUERYRBINFO(ctypes.Structure):
        _pack_ = 1 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8
        _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]
    return ctypes, SHQUERYRBINFO


def recycle_bin_info():
    """(bytes, cantidad) de la papelera, o None si no aplica."""
    if IS_MAC:  # sin "Acceso total al disco" macOS no deja leer la papelera: se saltea en silencio
        try:
            with os.scandir(MAC_TRASH) as it:
                entries = [e for e in it if e.name != ".DS_Store"]
            total = 0
            for e in entries:
                if e.is_dir(follow_symlinks=False):
                    for r, _d, fs in os.walk(e.path):
                        for f in fs:
                            try:
                                total += os.lstat(os.path.join(r, f)).st_size
                            except OSError:
                                pass
                else:
                    total += e.stat(follow_symlinks=False).st_size
            return total, len(entries)
        except OSError:
            return None
    if not IS_WIN:
        return None
    try:
        ctypes, S = _recycle_struct()
        info = S()
        info.cbSize = ctypes.sizeof(info)
        if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
            return int(info.i64Size), int(info.i64NumItems)
    except Exception:  # noqa: BLE001
        pass
    return None


def empty_recycle_bin() -> bool:
    if IS_MAC:  # se lo pide al Finder (la primera vez macOS pregunta si la app lo puede controlar)
        try:
            r = subprocess.run(["osascript", "-e", 'tell application "Finder" to empty trash'],
                               capture_output=True, timeout=600)
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    if not IS_WIN:
        return False
    try:
        import ctypes
        ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x1 | 0x2 | 0x4)  # sin confirmación/UI/sonido
        return True
    except Exception:  # noqa: BLE001
        return False


DUP_SECS = 300      # tope de tiempo para buscar duplicados (leer enteros archivos grandes puede llevar horas)
STALL_SECS = 20     # una carpeta que no contesta en este tiempo se avisa en pantalla


class _DupTimeout(Exception):
    pass


def _mac_materialize(mode):
    """Mac: con mode=1, leer algo que está solo en la nube falla al toque en vez de esperar la descarga.
    Vale solo para el hilo que lo llama. mode=0 vuelve a lo normal."""
    if not IS_MAC:
        return
    try:
        import ctypes
        # setiopolicy_np(IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_THREAD, mode)
        ctypes.CDLL(None).setiopolicy_np(3, 1, mode)
    except Exception:  # noqa: BLE001
        pass


class Analyzer:
    """Recorre una carpeta una sola vez y arma tops + recomendaciones."""

    def __init__(self, root, cancel=None, progress=None, now=None, downloads=None, temp_dirs=None,
                 cache_dirs=None, top_n=100, old_days=180, dep_days=30, dl_days=30,
                 dup_min=1 << 20, media_min=20 << 20, recycle=True, find_dups=True, map_tree=True,
                 map_min=512 << 10, map_k=40, dup_secs=DUP_SECS):
        self.root = os.path.abspath(str(root))
        if IS_MAC:  # "/Volumes/Macintosh HD" es un link a "/": sin resolverlo se recorre el disco dos veces
            self.root = os.path.realpath(self.root)
        self.dup_secs, self.dups_partial = dup_secs, False
        self.skipped_mounts: list = []
        self.devs = self._own_devs(self.root) if IS_MAC else None   # discos que se recorren (None = todos)
        self._seen_dirs: set = set()
        self._at = (time.monotonic(), self.root)     # última carpeta que se empezó a leer
        self.find_dups, self.map_on = find_dups, map_tree
        self.map_min, self.map_k = map_min, map_k
        self.cancel = cancel or threading.Event()
        self.progress = progress or (lambda msg: None)
        self.now = now or time.time()
        self.old_cut = self.now - old_days * DAY
        self.dep_days, self.dl_days = dep_days, dl_days
        self.dup_min, self.media_min, self.top_n = dup_min, media_min, top_n
        self.recycle = recycle
        dl = downloads if downloads is not None else Path.home() / "Downloads"
        self.downloads = _norm(dl)
        self.special = {}  # carpetas con tratamiento especial: temporales y caches globales
        for t in (default_temp_dirs() if temp_dirs is None else temp_dirs):
            if os.path.isdir(t):
                self.special[_norm(t)] = ("temp", "", str(t))
        for c, note in (default_cache_dirs() if cache_dirs is None else cache_dirs):
            if os.path.isdir(c):
                self.special[_norm(c)] = ("cache", note, str(c))
        self.sys_dirs = {_norm(s) for s in _sysdirs() if s}
        self.recs = {k: Rec(k, t, s, a, w) for k, t, s, a, w in REC_DEFS}
        self.heap: list = []
        self.by_size = defaultdict(list)
        self.dir_sizes: dict = {}
        self.projects: list = []
        self.n_files = self.n_dirs = self.cloud = self.errors = 0
        self._seen_special: set = set()
        self._last = 0.0

    # ── recorrido
    @staticmethod
    def _own_devs(root):
        """El disco de la carpeta. En Mac, "/" son dos volúmenes unidos (sistema y datos)."""
        devs = set()
        try:
            devs.add(os.stat(root).st_dev)
            pair = {os.stat(p).st_dev for p in ("/", "/System/Volumes/Data")}
            if devs & pair:
                devs |= pair
        except OSError:
            pass
        return devs or None

    def _enter_dir(self, path, st) -> bool:
        """False si no hay que entrar: ya se recorrió, es otro disco o está solo en la nube."""
        if getattr(st, "st_flags", 0) & SF_DATALESS:
            self.cloud += 1  # listarla haría que macOS la baje de internet
            return False
        if self.devs is not None and st.st_dev not in self.devs:
            self.skipped_mounts.append(str(path))  # disco externo, de red o Time Machine montado adentro
            return False
        if st.st_ino:  # en Windows scandir no lo informa (0)
            key = (st.st_dev, st.st_ino)
            if key in self._seen_dirs:
                return False
            self._seen_dirs.add(key)
        return True

    def _tick(self, path, extra=""):
        self._at = (time.monotonic(), str(path))
        t = time.time()
        if t - self._last > 0.25:
            self._last = t
            p = str(path)
            p = p if len(p) < 70 else "…" + p[-68:]
            self.progress(f"analizando… {self.n_files:,} archivos{extra} · {p}".replace(",", "."))

    def _file(self, path, name, size, mt, count_only, in_project, in_dl):
        entry = (size, path, mt, count_only)
        if len(self.heap) < self.top_n:
            heapq.heappush(self.heap, entry)
        elif size > self.heap[0][0]:
            heapq.heapreplace(self.heap, entry)
        if count_only:
            return
        ext = os.path.splitext(name)[1].lower()
        if size >= self.dup_min:
            self.by_size[size].append((path, mt, in_project))
        if in_dl and mt < self.now - self.dl_days * DAY:
            if ext in INSTALLER_EXT:
                self.recs["installers"].items.append(Item(path, size, f"bajado hace {age_txt(mt, self.now)}"))
            elif ext in ARCHIVE_EXT:
                self.recs["archives"].items.append(Item(path, size, f"bajado hace {age_txt(mt, self.now)}"))
        if not in_project and ext in MEDIA_EXT and size >= self.media_min and mt < self.old_cut:
            self.recs["media"].items.append(Item(path, size, f"sin tocar hace {age_txt(mt, self.now)}"))

    def _node(self, path, total, kids, small):
        """Arma el bloque de una carpeta: sus hijos más grandes y el resto junto en 'otros'."""
        name = os.path.basename(str(path).rstrip("\\/")) or str(path)
        if total < self.map_min or not kids:
            return MapNode(str(path), name, total, "dir")
        kids.sort(key=lambda k: -k.size)
        keep = [k for k in kids[:self.map_k] if k.size >= self.map_min]
        rest = small + sum(k.size for k in kids) - sum(k.size for k in keep)
        if rest > 0:
            keep.append(MapNode(None, "otros", rest, "rest"))
        return MapNode(str(path), name, total, "dir", keep)

    def walk(self, path, depth, count_only=False, in_project=False, in_dl=False, out=None):
        if self.cancel.is_set():
            raise Cancelled()
        self.n_dirs += 1
        self._tick(path)
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError:
            self.errors += 1
            return 0, 0.0
        here_project = (not count_only and not in_project
                        and any(os.path.splitext(e.name)[1].lower() in DAW_EXT for e in entries))
        proj = in_project or here_project
        total, newest, subdirs = 0, 0.0, []
        kids = [] if out is not None else None   # bloques del mapa
        small = 0
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                self.errors += 1
                continue
            attrs = getattr(st, "st_file_attributes", 0)
            if stat.S_ISLNK(st.st_mode) or attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                continue  # symlinks y junctions: no se siguen (evita loops y contar doble)
            if stat.S_ISDIR(st.st_mode):
                subdirs.append((e, st))
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            self.n_files += 1
            if attrs & CLOUD_MASK or getattr(st, "st_flags", 0) & SF_DATALESS:
                self.cloud += 1  # OneDrive/iCloud "solo en la nube": no ocupa disco, no se toca
                continue
            total += st.st_size
            newest = max(newest, st.st_mtime)
            self._file(e.path, e.name, st.st_size, st.st_mtime, count_only, proj, in_dl)
            if kids is not None:
                if st.st_size >= self.map_min:
                    kids.append(MapNode(e.path, e.name, st.st_size, "file"))
                else:
                    small += st.st_size

        for e, st in subdirs:
            name, n = e.name, _norm(e.path)
            if name in SKIP_DIRS or (SKIP_ABS and e.path in SKIP_ABS):
                continue
            if not self._enter_dir(e.path, st):
                continue
            if n in self.special:
                s, nw = self._special(n, depth + 1, kids)
            elif not count_only and name in CACHE_DIRS:
                s, nw = self.walk(e.path, depth + 1, True, out=kids)
                if s:
                    self.recs["cache"].items.append(Item(e.path, s, CACHE_DIRS[name], nw))
            elif not count_only and name in DEP_DIRS:
                s, nw = self.walk(e.path, depth + 1, True, out=kids)
                self._dep(e.path, name, st, s)
            else:
                co = (count_only or name in COUNT_ONLY_DIRS or n in self.sys_dirs
                      or os.path.splitext(name)[1].lower() in COUNT_ONLY_EXT)
                s, nw = self.walk(e.path, depth + 1, co, proj, in_dl or n == self.downloads, out=kids)
            total += s
            newest = max(newest, nw)
            if depth + 1 <= 2:
                self.dir_sizes[e.path] = (s, depth + 1)

        if here_project and depth >= 1 and newest:
            self.projects.append((str(path), total, newest))
        if out is not None:
            out.append(self._node(path, total, kids, small))
        return total, newest

    def _special(self, n, depth, out=None):
        kind, note, orig = self.special[n]
        self._seen_special.add(n)
        if kind == "cache":
            s, nw = self.walk(orig, depth, True, out=out)
            if s:
                self.recs["cache"].items.append(Item(orig, s, note, nw))
            return s, nw
        total, newest = 0, 0.0  # temporales: cada elemento de primer nivel por separado
        kids = [] if out is not None else None
        small = 0
        try:
            with os.scandir(orig) as it:
                entries = list(it)
        except OSError:
            self.errors += 1
            return 0, 0.0
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if not self._enter_dir(e.path, st):
                        continue
                    s, nw = self.walk(e.path, depth + 1, True, out=kids)
                    nw = max(nw, st.st_mtime)
                elif stat.S_ISREG(st.st_mode):
                    self.n_files += 1
                    s, nw = st.st_size, st.st_mtime
                    if kids is not None:
                        if s >= self.map_min:
                            kids.append(MapNode(e.path, e.name, s, "file"))
                        else:
                            small += s
                else:
                    continue
            except OSError:
                continue
            total += s
            newest = max(newest, nw)
            if s and nw < self.now - DAY:
                self.recs["temp"].items.append(Item(e.path, s, f"último uso hace {age_txt(nw, self.now)}", nw))
        if out is not None:
            out.append(self._node(orig, total, kids, small))
        return total, newest

    def _dep(self, path, name, st, size):
        manifests, cmd = DEP_DIRS[name]
        parent = os.path.dirname(path)
        found = [os.path.join(parent, m) for m in manifests if os.path.exists(os.path.join(parent, m))]
        if not found or not size:
            return
        try:
            last = max([st.st_mtime] + [os.stat(f).st_mtime for f in found])
        except OSError:
            return
        if last < self.now - self.dep_days * DAY:
            self.recs["deps"].items.append(
                Item(path, size, f"se reinstala con «{cmd}» · proyecto quieto hace {age_txt(last, self.now)}"))

    # ── duplicados
    def _dups(self):
        groups = [(size, v) for size, v in self.by_size.items() if len(v) > 1]
        groups.sort(key=lambda g: -g[0] * (len(g[1]) - 1))  # primero donde más espacio hay para recuperar
        end = time.monotonic() + self.dup_secs
        read = 0

        def on_chunk(n):
            nonlocal read
            read += n
            self._tick(cur, f" · duplicados {i + 1}/{len(groups)} · leídos {human(read)}")
            if time.monotonic() > end:
                raise _DupTimeout()

        i, cur = 0, ""
        try:
            for i, (size, files) in enumerate(groups):
                if self.cancel.is_set():
                    raise Cancelled()
                if time.monotonic() > end:
                    raise _DupTimeout()
                by_part = defaultdict(list)
                ids = set()
                for f in files:
                    cur = f[0]
                    on_chunk(0)
                    try:
                        st = os.stat(f[0])
                        if st.st_ino:  # el mismo archivo con dos rutas NO es un duplicado: borrar una lo perdería
                            if (st.st_dev, st.st_ino) in ids:
                                continue
                            ids.add((st.st_dev, st.st_ino))
                        by_part[partial_hash(f[0], size)].append(f)
                    except OSError:
                        continue
                for cands in by_part.values():
                    if len(cands) < 2:
                        continue
                    by_full = defaultdict(list)
                    for f in cands:
                        cur = f[0]
                        try:
                            by_full[hash_file(f[0], self.cancel, on_chunk)].append(f)
                        except OSError:
                            continue
                    for same in by_full.values():
                        if len(same) > 1:
                            self._dup_group(same, size)
        except _DupTimeout:
            self.dups_partial = True  # lo encontrado hasta acá sirve: cada grupo se comparó entero

    def _dup_group(self, same, size):
        free = sorted([f for f in same if not f[2]], key=lambda f: (f[1], len(f[0])))  # fuera de proyectos
        in_proj = [f for f in same if f[2]]
        if len(free) < 2:
            return  # nunca se propone la única copia "suelta" ni copias dentro de proyectos (in_proj)
        keep = free[0]
        for f in free[1:]:
            self.recs["dups"].items.append(Item(f[0], size, dup_where(f[0], keep[0]), ref=keep[0]))

    # ── armado final
    def run(self) -> Report:
        t0 = time.time()
        rep = Report(self.root)
        top = [] if self.map_on else None
        total, _ = self.walk(self.root, 0, in_dl=is_inside(self.root, self.downloads), out=top)
        rep.tree = top[0] if top else None
        for n in list(self.special):  # temporales/caches que quedaron fuera de la carpeta analizada
            if n not in self._seen_special:
                self._special(n, 1)
        if self.find_dups:
            self._dups()
        for p, size, newest in self.projects:
            if newest < self.old_cut and size:
                self.recs["projects"].items.append(Item(p, size, f"último cambio hace {age_txt(newest, self.now)}"))
        if self.recycle:
            info = recycle_bin_info()
            if info and info[0]:
                self.recs["bin"].items.append(Item(BIN_PATH, info[0], f"{info[1]} elementos"))
        for r in self.recs.values():
            r.items.sort(key=lambda it: -it.size)
        rep.recs = [r for r in self.recs.values() if r.items]
        rep.total, rep.n_files, rep.n_dirs = total, self.n_files, self.n_dirs
        rep.cloud, rep.errors = self.cloud, self.errors
        rep.dups_partial, rep.skipped_mounts = self.dups_partial, self.skipped_mounts
        rep.top_files = [(s, mt, p, co) for s, p, mt, co in sorted(self.heap, reverse=True)]
        d1 = sorted(((p, s) for p, (s, d) in self.dir_sizes.items() if d == 1), key=lambda x: -x[1])
        kids = defaultdict(list)
        for p, (s, d) in self.dir_sizes.items():
            if d == 2:
                kids[os.path.dirname(p)].append((p, s))
        rep.top_dirs = [(p, s, sorted(kids[p], key=lambda x: -x[1])[:6]) for p, s in d1[:20]]
        rep.elapsed = time.time() - t0
        rep.created = time.time()
        return rep


def analyze(root, cancel=None, progress=None, **kw) -> Report:
    an = Analyzer(root, cancel, progress, **kw)
    stop = threading.Event()

    def watch():  # si el sistema no contesta, que se vea dónde está parado
        while not stop.wait(2):
            t, path = an._at
            secs = int(time.monotonic() - t)
            if secs >= STALL_SECS:
                hint = "fijate si hay un cartel de permiso de macOS" if IS_MAC else "el disco no contesta"
                an.progress(f"hace {secs} s que espero esta carpeta ({hint}) · {path[-68:]}")

    threading.Thread(target=watch, daemon=True).start()
    _mac_materialize(1)
    try:
        return an.run()
    finally:
        _mac_materialize(0)
        stop.set()


# ───────────────────────────── motor: BORRADO ─────────────────────────────

def is_protected(p) -> bool:
    """Lo que la app se niega a borrar aunque se lo pidas."""
    a = os.path.abspath(str(p))
    if is_disk_root(a):
        return True  # raíz de un disco
    home = os.path.abspath(str(Path.home()))
    if is_inside(home, a):
        return True  # el home o algo que lo contiene
    for name in ("Desktop", "Documents", "Downloads", "Music", "Pictures", "Videos", "AppData", "OneDrive",
                 "Escritorio", "Documentos", "Descargas", "Música", "Imágenes",
                 "Library", "Movies", "Public", "Applications", ".Trash"):
        if _norm(a) == _norm(os.path.join(home, name)):
            return True
    temps = default_temp_dirs()
    for t in temps:
        if _norm(a) == _norm(t):
            return True  # la carpeta TEMP en sí no, su contenido sí
    in_temp = any(is_inside(a, t) for t in temps)  # en Mac la temporal vive dentro de /private
    win_temp = os.path.join(os.environ.get("WINDIR", ""), "Temp")
    for sd in _sysdirs():
        if sd and is_inside(a, sd) and not in_temp:
            if not (os.environ.get("WINDIR") and is_inside(a, win_temp) and _norm(a) != _norm(win_temp)):
                return True
    return False


def path_size(p) -> int:
    try:
        st = os.lstat(p)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    total = 0
    for root, _d, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def delete_paths(paths, cancel=None, emit=None, log_dir=None):
    """Borra para siempre (libera espacio de verdad). Devuelve dict con freed/deleted/errors/log_path."""
    emit = emit or (lambda *a: None)
    log_dir = Path(log_dir) if log_dir else DELETE_LOG_DIR
    res = dict(freed=0, deleted=[], errors=0, log_path="")
    log = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        lp = log_dir / f"{datetime.now():%Y-%m-%d_%H%M%S}_borrado.log"
        log = open(lp, "w", encoding="utf-8")
        log.write(f"# {APP_NAME} {VERSION} · borrado · {datetime.now().isoformat(timespec='seconds')}\n")
        res["log_path"] = str(lp)
    except OSError:
        pass

    def record(status, p, size=0, msg=""):
        if log:
            log.write(f"{status}\t{size}\t{p}\t{msg}\n")
            log.flush()

    def on_rm_error(func, path, exc_info=None):
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except OSError:
            pass  # en uso o sin permiso: queda, se cuenta abajo

    try:
        for i, p in enumerate(paths, 1):
            if cancel is not None and cancel.is_set():
                emit("log", "warn", "Borrado cancelado. Lo que quedaba no se tocó.")
                break
            emit("current", f"borrando [{i}/{len(paths)}] {p}")
            if is_protected(p):
                res["errors"] += 1
                emit("log", "err", f"Protegido, no lo borro: {p}")
                record("PROTEGIDO", p)
                continue
            if not os.path.lexists(p):
                continue
            before = path_size(p)
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    if sys.version_info >= (3, 12):
                        shutil.rmtree(p, onexc=on_rm_error)
                    else:
                        shutil.rmtree(p, onerror=on_rm_error)
                else:
                    remove_file(p)
            except OSError as e:
                emit("log", "err", f"No pude borrar {p}: {e}")
            left = path_size(p) if os.path.lexists(p) else 0
            res["freed"] += max(0, before - left)
            if os.path.lexists(p):
                res["errors"] += 1
                record("PARCIAL" if left < before else "ERROR", p, before - left)
                if left < before:
                    emit("log", "warn", f"Borrado parcial (algo estaba en uso): {p}")
                else:
                    emit("log", "err", f"No se pudo borrar (en uso o sin permiso): {p}")
            else:
                res["deleted"].append(p)
                record("BORRADO", p, before)
    finally:
        if log:
            log.close()
    return res


# ───────────────────────────── motor: PRESETS / PROGRAMADO ─────────────────────────────

PRESETS = {
    "limpieza": dict(
        title="Limpieza semanal", action="delete", recs=("bin", "temp", "cache", "deps", "installers"),
        desc="Borra solo lo [SEGURO]: papelera, temporales, caches, dependencias de proyectos quietos "
             "e instaladores viejos de Descargas. Nunca toca lo de REVISAR ni lo del HDD."),
    "sesiones": dict(
        title="Sesiones viejas", action="vault", recs=("projects", "media"),
        desc="Guarda en el HDD (MOVER, verificado con SHA-256) los proyectos de DAW/video y la media pesada "
             "sin tocar hace más de 6 meses, con ruta completa."),
}
CACHE_QUIET_DAYS = 2   # una cache usada hace menos que esto puede estar abierta (VS Code, next dev…)


def preset_paths(rep, key, now=None):
    """Lo que tocaría un preset: (rutas, bytes, salteados[(ruta, motivo)])."""
    now = now or time.time()
    paths, skipped, total = [], [], 0
    for r in rep.recs:
        if r.key not in PRESETS[key]["recs"]:
            continue
        for it in r.items:
            if r.key == "cache" and it.mtime > now - CACHE_QUIET_DAYS * DAY:
                skipped.append((it.path, f"se usó en los últimos {CACHE_QUIET_DAYS} días, puede estar abierta"))
                continue
            paths.append(it.path)
            total += it.size
    return paths, total, skipped


def run_preset(key, root, dest=None, cancel=None, emit=None, **analyze_kw):
    """Corre un preset entero sin preguntar nada (modo programado). Devuelve un resumen."""
    emit = emit or (lambda *a: None)
    cancel = cancel or threading.Event()
    p = PRESETS[key]
    res = dict(preset=key, title=p["title"], found=0, done=0, freed=0, errors=0, skipped=0, log_path="", note="")
    if p["action"] == "vault" and not (dest and os.path.isdir(dest)):
        res["note"] = f"el destino no está conectado ({dest or 'sin elegir'}), no hice nada"
        return res
    emit("log", "info", f"analizando {root}…")
    analyze_kw["recycle"] = False  # la papelera es la red de seguridad: sin nadie mirando, nunca se vacía
    rep = analyze(root, cancel, find_dups=False, map_tree=False, **analyze_kw)
    paths, total, skipped = preset_paths(rep, key)
    paths = [x for x in paths if x != BIN_PATH]
    res.update(found=total, skipped=len(skipped))
    for path, why in skipped:
        emit("log", "info", f"salteo {path}: {why}")
    if not paths:
        res["note"] = "nada para hacer"
        return res

    if p["action"] == "delete":
        if paths:
            d = delete_paths(paths, cancel, emit)
            res["freed"] += d["freed"]
            res["done"] += len(d["deleted"])
            res["errors"] += d["errors"]
            res["log_path"] = d["log_path"]
        return res

    ok = []
    for path in paths:  # sin nadie mirando: cualquier aviso del preflight = no se toca
        errs, warns = preflight([path], dest, MODE_MOVE)
        if errs or warns:
            res["skipped"] += 1
            emit("log", "warn", f"salteo {path}: {(errs + warns)[0].splitlines()[0]}")
        else:
            ok.append(path)
    if ok:
        st = run_job(ok, dest, MODE_MOVE, cancel, emit, 0, True)
        res.update(freed=st["freed"], done=st["deleted"], log_path=st["log_path"])
        res["errors"] += st["errors"]
        res["skipped"] += st["skipped"]
        if st["aborted"]:
            res["note"] = "no entra en el destino, no hice nada"
        elif st["cancelled"]:
            res["note"] = "cancelado"
    return res


def auto_main(argv) -> int:
    """Entrada sin ventana: limpia_guarda.py --preset limpieza|sesiones [--root X] [--dest Y]."""
    import argparse
    ap = argparse.ArgumentParser(prog="limpia_guarda", description=f"{APP_NAME} en modo programado")
    ap.add_argument("--preset", choices=list(PRESETS), required=True)
    ap.add_argument("--root", help="carpeta a analizar (por defecto la de la app)")
    ap.add_argument("--dest", help="destino en el HDD (por defecto el de la app)")
    a = ap.parse_args(argv)
    cfg = load_config()
    root = a.root or cfg.get("an_root") or str(Path.home())
    dest = a.dest or cfg.get("dest", "")
    notes = []

    def emit(kind, *args):
        if kind == "log" and args[0] in ("warn", "err") and len(notes) < 40:
            notes.append(f"    {args[0]}: {args[1]}")

    try:
        res = run_preset(a.preset, root, dest, None, emit)
    except Exception as e:  # noqa: BLE001
        res = dict(title=PRESETS[a.preset]["title"], done=0, freed=0, errors=1, skipped=0, log_path="",
                   note=f"falló: {e}")
    line = (f"{datetime.now():%Y-%m-%d %H:%M}  {res['title']} · {root} · liberado {human(res['freed'])} · "
            f"{res['done']} hechos · {res['skipped']} salteados · {res['errors']} errores")
    if res.get("note"):
        line += f" · {res['note']}"
    if res.get("log_path"):
        line += f" · log: {res['log_path']}"
    add_freed(res["freed"])
    try:
        AUTO_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(AUTO_LOG, "a", encoding="utf-8") as f:
            f.write("\n".join([line] + notes) + "\n")
    except OSError:
        pass
    print(line)
    return 1 if res["errors"] else 0


# Programador de tareas de Windows (en Mac, launchd: más abajo)
SCHEDULER = "launchd de macOS" if IS_MAC else "el Programador de tareas de Windows"
OS_NAME = "macOS" if IS_MAC else "Windows"
WHEN_OPTIONS = [("cada domingo", "Sunday"), ("cada lunes", "Monday"), ("cada martes", "Tuesday"),
                ("cada miércoles", "Wednesday"), ("cada jueves", "Thursday"), ("cada viernes", "Friday"),
                ("cada sábado", "Saturday"), ("el día 1 de cada mes", "M1")]
HOURS = [f"{h:02d}:00" for h in range(24)]
AUTO_DEFAULTS = {"limpieza": ("cada domingo", "20:00"), "sesiones": ("el día 1 de cada mes", "20:00")}
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")
NO_WINDOW = 0x08000000


def task_name(key) -> str:
    return f"\\{TASK_FOLDER}\\{key}"


def task_command(key, root, dest):
    """(programa, argumentos) que va a ejecutar Windows. Con pythonw no aparece ninguna ventana."""
    if getattr(sys, "frozen", False):  # el .exe de PyInstaller
        cmd, args = sys.executable, []
    else:
        py = Path(sys.executable)
        pyw = py.with_name("pythonw.exe")
        cmd, args = str(pyw if pyw.exists() else py), [os.path.abspath(__file__)]
    args += ["--preset", key, "--root", root]
    if dest:
        args += ["--dest", dest]
    return cmd, subprocess.list2cmdline(args)


def task_xml(key, when, hour, root, dest, now=None) -> str:
    from xml.sax.saxutils import escape
    code = dict(WHEN_OPTIONS)[when]
    start = datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d") + f"T{hour}:00"
    if code == "M1":
        sched = ("<ScheduleByMonth><DaysOfMonth><Day>1</Day></DaysOfMonth><Months>"
                 + "".join(f"<{m}/>" for m in MONTHS) + "</Months></ScheduleByMonth>")
    else:
        sched = f"<ScheduleByWeek><DaysOfWeek><{code}/></DaysOfWeek><WeeksInterval>1</WeeksInterval></ScheduleByWeek>"
    cmd, args = task_command(key, root, dest)
    user = "\\".join(x for x in (os.environ.get("USERDOMAIN"), os.environ.get("USERNAME")) if x)
    workdir = os.path.dirname(cmd if getattr(sys, "frozen", False) else os.path.abspath(__file__))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{escape(f"{APP_NAME} · {PRESETS[key]['title']}")}</Description></RegistrationInfo>
  <Triggers><CalendarTrigger><StartBoundary>{start}</StartBoundary><Enabled>true</Enabled>{sched}</CalendarTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT6H</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(cmd)}</Command><Arguments>{escape(args)}</Arguments><WorkingDirectory>{escape(workdir)}</WorkingDirectory></Exec></Actions>
</Task>
"""


def _schtasks(*args):
    return subprocess.run(["schtasks", *args], capture_output=True, encoding="oem", errors="replace",
                          creationflags=NO_WINDOW if sys.platform.startswith("win") else 0)


# launchd (Mac): un .plist por tarea en ~/Library/LaunchAgents
LAUNCHD_PREFIX = "com.teskadev.limpiaguarda"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
WEEKDAYS = {"Sunday": 0, "Monday": 1, "Tuesday": 2, "Wednesday": 3, "Thursday": 4, "Friday": 5, "Saturday": 6}


def launchd_label(key) -> str:
    return f"{LAUNCHD_PREFIX}.{key}"


def launchd_plist_path(key) -> Path:
    return LAUNCH_AGENTS / f"{launchd_label(key)}.plist"


def launchd_args(key, root, dest) -> list:
    if getattr(sys, "frozen", False):  # el ejecutable adentro de LimpiaGuarda.app
        args = [sys.executable]
    else:
        args = [sys.executable, os.path.abspath(__file__)]
    args += ["--preset", key, "--root", root]
    if dest:
        args += ["--dest", dest]
    return args


def launchd_plist(key, when, hour, root, dest) -> dict:
    code = dict(WHEN_OPTIONS)[when]
    h = int(hour.split(":")[0])
    cal = {"Day": 1, "Hour": h, "Minute": 0} if code == "M1" else {"Weekday": WEEKDAYS[code], "Hour": h, "Minute": 0}
    return {"Label": launchd_label(key), "ProgramArguments": launchd_args(key, root, dest),
            "StartCalendarInterval": cal, "ProcessType": "Background", "LowPriorityIO": True,
            "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}


def mac_translocated() -> bool:
    """macOS corre la app desde una carpeta temporal si no la moviste a Aplicaciones."""
    return getattr(sys, "frozen", False) and "/AppTranslocation/" in sys.executable


def _launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, errors="replace")


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _mac_schedule(key, when, hour, root, dest):
    import plistlib
    if mac_translocated():
        return False, ("Primero mové LimpiaGuarda a la carpeta Aplicaciones y abrila desde ahí. "
                       "Si no, macOS la corre desde una carpeta temporal que después desaparece.")
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    path = launchd_plist_path(key)
    _launchctl("bootout", f"{_gui_domain()}/{launchd_label(key)}")  # si ya estaba, se reemplaza
    with open(path, "wb") as f:
        plistlib.dump(launchd_plist(key, when, hour, root, dest), f)
    r = _launchctl("bootstrap", _gui_domain(), str(path))
    if r.returncode != 0:
        r = _launchctl("load", "-w", str(path))  # forma vieja, por si acaso
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def _mac_unschedule(key):
    path = launchd_plist_path(key)
    _launchctl("bootout", f"{_gui_domain()}/{launchd_label(key)}")
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        return False, str(e)
    return True, ""


def _mac_run_now(key):
    r = _launchctl("kickstart", f"{_gui_domain()}/{launchd_label(key)}")
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def schedule_task(key, when, hour, root, dest):
    """Crea (o reemplaza) la tarea. Devuelve (ok, mensaje)."""
    if IS_MAC:
        return _mac_schedule(key, when, hour, root, dest)
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    try:
        with open(tmp, "w", encoding="utf-16") as f:
            f.write(task_xml(key, when, hour, root, dest))
        r = _schtasks("/Create", "/TN", task_name(key), "/XML", tmp, "/F")
        return r.returncode == 0, (r.stdout or r.stderr).strip()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def unschedule_task(key):
    if IS_MAC:
        return _mac_unschedule(key)
    r = _schtasks("/Delete", "/TN", task_name(key), "/F")
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def task_exists(key) -> bool:
    if IS_MAC:
        return launchd_plist_path(key).is_file()
    try:
        return _schtasks("/Query", "/TN", task_name(key)).returncode == 0
    except OSError:
        return False


def run_task_now(key):
    if IS_MAC:
        return _mac_run_now(key)
    r = _schtasks("/Run", "/TN", task_name(key))
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def _stats_path() -> Path:
    return DELETE_LOG_DIR / "total.json"   # se calcula al usarlo (así las pruebas lo pueden redirigir)


def total_freed() -> int:
    try:
        return int(json.loads(_stats_path().read_text(encoding="utf-8")).get("freed", 0))
    except Exception:  # noqa: BLE001
        return 0


def add_freed(n) -> int:
    """Suma al contador histórico de espacio liberado. Devuelve el total nuevo."""
    tot = total_freed() + max(0, int(n or 0))
    try:
        _stats_path().parent.mkdir(parents=True, exist_ok=True)
        _stats_path().write_text(json.dumps({"freed": tot}), encoding="utf-8")
    except OSError:
        pass
    return tot


def read_auto_log(n=14) -> list:
    try:
        lines = AUTO_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return lines[-n:]


# ───────────────────────────── mapa visual (squarified treemap) ─────────────────────────────

def squarify(items, x, y, w, h):
    """items: [(tamaño, obj)] de mayor a menor. Devuelve [(x, y, w, h, obj)] con rectángulos lo más cuadrados posible."""
    items = [(s, o) for s, o in items if s > 0]
    total = sum(s for s, _ in items)
    if total <= 0 or w <= 0 or h <= 0:
        return []
    scale = w * h / total
    rest = [(s * scale, o) for s, o in items]
    out = []

    def worst(row, side):
        s = sum(a for a, _ in row)
        mx, mn = row[0][0], row[-1][0]
        return max(side * side * mx / (s * s), (s * s) / (side * side * mn))

    while rest:
        side = min(w, h)
        if side <= 0:
            break
        row, i = [rest[0]], 1
        while i < len(rest) and worst(row + [rest[i]], side) <= worst(row, side):
            row.append(rest[i])
            i += 1
        rest = rest[i:]
        s = sum(a for a, _ in row)
        if w >= h:  # columna a la izquierda
            cw, yy = s / h, y
            for a, o in row:
                out.append((x, yy, cw, a / cw, o))
                yy += a / cw
            x, w = x + cw, w - cw
        else:       # fila arriba
            rh, xx = s / w, x
            for a, o in row:
                out.append((xx, y, a / rh, rh, o))
                xx += a / rh
            y, h = y + rh, h - rh
    return out


# ───────────────────────────── config / SO ─────────────────────────────

def migrate_legacy():
    """Primera vez como Limpia&Guarda: trae la config y los logs de Teska Vault. No borra nada.
    Solo se llama desde main(), nunca desde las pruebas."""
    msgs = []
    try:
        if not CONFIG_PATH.exists() and LEGACY_CONFIG_PATH.is_file():
            shutil.copy2(LEGACY_CONFIG_PATH, CONFIG_PATH)  # la vieja queda como respaldo
            msgs.append(f"config copiada de {LEGACY_CONFIG_PATH.name}")
    except OSError as e:
        msgs.append(f"no pude copiar la config vieja: {e}")
    try:
        if not DELETE_LOG_DIR.exists() and LEGACY_DELETE_LOG_DIR.is_dir():
            os.rename(LEGACY_DELETE_LOG_DIR, DELETE_LOG_DIR)  # renombrar: los logs no se pierden
            msgs.append(f"logs movidos de {LEGACY_DELETE_LOG_DIR.name} a {DELETE_LOG_DIR.name}")
    except OSError:
        try:
            shutil.copytree(LEGACY_DELETE_LOG_DIR, DELETE_LOG_DIR)
            msgs.append(f"logs copiados de {LEGACY_DELETE_LOG_DIR.name} a {DELETE_LOG_DIR.name}")
        except OSError as e:
            msgs.append(f"no pude traer los logs viejos: {e}")
    return msgs


def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def open_folder(path):
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def reveal(path):
    """Abre el explorador con el archivo seleccionado."""
    if sys.platform.startswith("win") and os.path.exists(path):
        subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    elif IS_MAC and os.path.exists(path):
        subprocess.Popen(["open", "-R", path])  # Finder con el archivo seleccionado
    else:
        open_folder(path if os.path.isdir(path) else os.path.dirname(path))


# ───────────────────────────── GUI ─────────────────────────────
# Identidad TESKADEV (familia APP // 01). Los colores salen de teska_tokens.py: acá no se escribe ninguno a mano.
#   VERDE = acción principal y lo activo · ÁMBAR = avisos, revisar y procesando · ROJO = borrar y errores
#   CELESTE = color propio del producto: la pantalla del disco y todo lo del HDD. Nunca informa un estado.
# Cada pestaña es un asistente: una pregunta por pantalla y un botón principal.

BG, PANEL, PANEL_HI, INSET = T.BASE, T.SURFACE, T.ELEVATED, T.INSET
LINE, LINE_HI = T.LINE, T.LINE_HI
TEXT, MUTED, FAINT = T.TX, T.TX_2, T.TX_3
GREEN, AMBER, RED = T.GREEN, T.AMBER, T.RED
OWN, OWN_INK = T.PRODUCT["limpiaguarda"]

FAMILY = "APP // 01"
SIGNATURE = "TESKADEV // VALENTÍN ALSINA"
JP_PRODUCT = "整理"     # seiri: ordenar y descartar (tokens.json → productos)
JP_BRAND = "テスカ"     # Tesuka (tokens.json → jp.marca)

# ── tipografía. Las TTF viajan en fuentes/ y se registran solo para este proceso (load_fonts).
READ, SEMI, DATA, DATA_B, TITLE, JP = "read", "semi", "data", "data_b", "title", "jp"
# por cada uso: candidatos (familia, peso) en orden. Windows nombra aparte los pesos intermedios
# ("Geist SemiBold"); macOS los agrupa en la familia. El último es la fuente del sistema.
_MONO_SYS = "Consolas" if IS_WIN else ("Menlo" if IS_MAC else "DejaVu Sans Mono")
_READ_SYS = "Segoe UI" if IS_WIN else ("Helvetica Neue" if IS_MAC else "DejaVu Sans")
_FACES = {
    READ: [("Geist", "normal"), (_READ_SYS, "normal")],
    SEMI: [("Geist SemiBold", "normal"), ("Geist", "bold"), (_READ_SYS, "bold")],
    DATA: [("JetBrains Mono Medium", "normal"), ("JetBrains Mono", "normal"), (_MONO_SYS, "normal")],
    DATA_B: [("JetBrains Mono", "bold"), (_MONO_SYS, "bold")],
    TITLE: [("Archivo ExtraBold", "normal"), ("Archivo", "bold"), (_READ_SYS, "bold")],
    JP: [("Zen Kaku Gothic New", "normal"), ("Yu Gothic UI", "normal"), ("Hiragino Sans", "normal"),
         ("Noto Sans CJK JP", "normal"), (_READ_SYS, "normal")],
}
_FACE = {k: v[-1] for k, v in _FACES.items()}   # lo elegido; hasta setup_ui(), lo del sistema
_FONTS: dict = {}
SCALE = 1.0          # 1.0 = 100 %, 1.5 = 150 %… (setup_ui)
REDUCE_MOTION = False


def asset(*parts) -> Path:
    """Archivo que viaja con la app: junto al .py, o dentro del paquete de PyInstaller."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).joinpath(*parts)


def load_fonts() -> int:
    """Registra las TTF de fuentes/ solo para este proceso (no instala nada). Devuelve cuántas entraron.
    Windows: GDI con FR_PRIVATE. Mac: CoreText con alcance de proceso. Si falla, quedan las del sistema.
    En Mac hay que llamarla antes de crear la ventana."""
    n = 0
    try:
        files = sorted(asset("fuentes").glob("*.ttf"))
        import ctypes
        if IS_WIN:
            add = ctypes.windll.gdi32.AddFontResourceExW
            for f in files:
                n += bool(add(str(f), 0x10, 0))     # 0x10 = FR_PRIVATE
        elif IS_MAC:
            base = "/System/Library/Frameworks/{0}.framework/{0}"
            cf, ct = (ctypes.CDLL(base.format(x)) for x in ("CoreFoundation", "CoreText"))
            cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
            cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long,
                                                                   ctypes.c_ubyte]
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            ct.CTFontManagerRegisterFontsForURL.restype = ctypes.c_bool
            ct.CTFontManagerRegisterFontsForURL.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
            for f in files:
                raw = os.fsencode(str(f))
                url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), 0)
                if url:
                    n += bool(ct.CTFontManagerRegisterFontsForURL(url, 1, None))    # 1 = alcance de proceso
                    cf.CFRelease(url)
    except Exception:  # noqa: BLE001
        pass
    return n


def system_reduce_motion() -> bool:
    """¿El sistema pide menos movimiento? (Windows: efectos de animación · Mac: reducir movimiento)"""
    try:
        if IS_WIN:
            import ctypes
            on = ctypes.c_int(1)
            if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0):
                return not on.value     # SPI_GETCLIENTAREAANIMATION
        elif IS_MAC:
            r = subprocess.run(["defaults", "read", "com.apple.universalaccess", "reduceMotion"],
                               capture_output=True, text=True, timeout=2)
            return r.stdout.strip() == "1"
    except Exception:  # noqa: BLE001
        pass
    return False


def setup_ui(root):
    """Escala, fuentes y movimiento. Se llama una vez, antes de dibujar."""
    global SCALE, REDUCE_MOTION
    SCALE = 1.0 if IS_MAC else max(1.0, root.winfo_fpixels("1i") / 96)
    REDUCE_MOTION = system_reduce_motion()
    have = set(tkfont.families(root))
    for k, opts in _FACES.items():
        _FACE[k] = next((o for o in opts if o[0] in have), opts[-1])
    _FONTS.clear()


def px(n) -> int:
    """Píxeles de diseño (a 100 %) → píxeles de esta pantalla."""
    return max(1, round(n * SCALE)) if n > 0 else 0


def mix(c1, c2, t):
    """Mezcla dos colores #rrggbb (t=0 → c1, t=1 → c2)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def font(size, kind=READ, underline=False):
    """Tamaño en píxeles de diseño. READ/SEMI = Geist · DATA/DATA_B = JetBrains Mono · TITLE = Archivo · JP."""
    fam, weight = _FACE[kind]
    out = (fam, -px(max(size, T.SIZE_LABEL)), weight)
    return out + ("underline",) if underline else out


def measure(fnt):
    f = _FONTS.get(fnt)
    if f is None:
        f = _FONTS[fnt] = tkfont.Font(font=fnt)
    return f


def fit(text, fnt, maxw):
    """Recorta el texto con … para que entre en maxw píxeles."""
    f = measure(fnt)
    if maxw <= 0:
        return ""
    if f.measure(text) <= maxw:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if f.measure(text[:mid] + "…") <= maxw:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…" if lo else ""


def ease(t) -> float:
    """cubic-bezier(.16, 1, .3, 1): sin rebote, frena seco."""
    if t <= 0 or t >= 1:
        return 0.0 if t <= 0 else 1.0
    lo, hi = 0.0, 1.0
    for _ in range(18):
        u = (lo + hi) / 2
        x = 3 * u * (1 - u) ** 2 * .16 + 3 * u * u * (1 - u) * .3 + u ** 3
        lo, hi = (u, hi) if x < t else (lo, u)
    u = (lo + hi) / 2
    return 3 * u * (1 - u) ** 2 + 3 * u * u * (1 - u) + u ** 3


def segments(c, x0, y0, x1, y1, n, color_of, gap=T.SIZE_SEG_GAP):
    """Barra segmentada. color_of(i) da el color del segmento i (0 = izquierda)."""
    g = px(gap)
    w = (x1 - x0 - g * (n - 1)) / n
    for i in range(n):
        x = x0 + i * (w + g)
        c.create_rectangle(round(x), y0, round(x + w), y1, fill=color_of(i), outline="")


def round_rect(c, x0, y0, x1, y1, r, **kw):
    pts = [x0 + r, y0, x0 + r, y0, x1 - r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y0 + r, x1, y1 - r, x1, y1 - r,
           x1, y1, x1 - r, y1, x1 - r, y1, x0 + r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y1 - r, x0, y0 + r,
           x0, y0 + r, x0, y0]
    return c.create_polygon(pts, smooth=True, **kw)


if tk is not None:
    import tkinter.font as tkfont

    class FlatButton(tk.Canvas):
        """Botón dibujado (los tk.Button de macOS ignoran los colores): 32 px, radio 4 y baja 1 px al apretarlo."""

        KEYS = ("text", "font", "bg", "fg", "state", "disabledforeground", "highlightbackground")

        def __init__(self, parent, command=None, height=T.SIZE_CONTROL, padx=12, **kw):
            self._active = (kw.pop("activebackground", TEXT), kw.pop("activeforeground", BG))
            self._saved = None  # colores de antes del hover
            self._down = False
            self._command = command
            self._o = {"text": "", "font": font(12, DATA_B), "bg": PANEL, "fg": TEXT, "state": "normal",
                       "disabledforeground": FAINT, "highlightbackground": LINE_HI}
            self._o.update({k: kw.pop(k) for k in self.KEYS if k in kw})
            super().__init__(parent, bg=parent.cget("bg"), highlightthickness=0, bd=0, height=px(height),
                             width=measure(self._o["font"]).measure(self._o["text"]) + 2 * px(padx), **kw)
            self.bind("<Configure>", lambda e: self._draw())
            self.bind("<Enter>", lambda e: self._set_hover(True))
            self.bind("<Leave>", lambda e: self._set_hover(False))
            self.bind("<ButtonPress-1>", lambda e: self._press(True))
            self.bind("<ButtonRelease-1>", self._click)

        def _draw(self):
            self.delete("all")
            o, w, h = self._o, self.winfo_width(), self.winfo_height()
            on = o["state"] != "disabled"
            round_rect(self, 0, 0, w - 1, h - 1, px(T.SIZE_RADIUS), fill=o["bg"], outline=o["highlightbackground"])
            self.create_text(w / 2, h / 2 + (1 if self._down else 0), text=o["text"], font=o["font"],
                             fill=o["fg"] if on else o["disabledforeground"])

        def _press(self, on):
            if on and self._o["state"] == "disabled":
                return
            self._down = on
            self._draw()

        def _set_hover(self, on):
            if on and self._saved is None and self._o["state"] != "disabled":
                self._saved = (self._o["bg"], self._o["fg"])
                self._o["bg"], self._o["fg"] = self._active
            elif not on and self._saved is not None:
                self._o["bg"], self._o["fg"] = self._saved
                self._saved = None
            if not on:
                self._down = False
            self._draw()

        def _click(self, e):
            inside = 0 <= e.x < self.winfo_width() and 0 <= e.y < self.winfo_height()
            self._press(False)
            if inside and self._o["state"] != "disabled" and self._command:
                self._set_hover(False)
                self._command()

        def invoke(self):
            if self._o["state"] != "disabled" and self._command:
                return self._command()

        def cget(self, key):
            return self._o[key] if key in self._o else super().cget(key)

        __getitem__ = cget

        def configure(self, cnf=None, **kw):
            if "command" in kw:
                self._command = kw.pop("command")
            if "activebackground" in kw or "activeforeground" in kw:
                self._active = (kw.pop("activebackground", self._active[0]),
                                kw.pop("activeforeground", self._active[1]))
            if self._saved is not None and (kw.get("state") == "disabled" or {"bg", "fg"} & set(kw)):
                self._set_hover(False)  # un cambio explícito de colores o estado le gana al hover
            mine = {k: kw.pop(k) for k in self.KEYS if k in kw}
            if mine:
                self._o.update(mine)
                self._draw()
            if cnf or kw or not mine:
                return super().configure(cnf, **kw)

        config = configure

    class Tip:
        """Cartelito de ayuda que aparece al dejar el mouse quieto sobre algo."""

        def __init__(self, w, text):
            self.w, self.text, self.top, self.job = w, text, None, None
            w.bind("<Enter>", self._arm, add="+")
            w.bind("<Leave>", self._hide, add="+")
            w.bind("<ButtonPress>", self._hide, add="+")

        def _arm(self, e=None):
            self._hide()
            self.job = self.w.after(550, self._show)

        def _show(self):
            self.job = None
            if self.top or not self.w.winfo_exists():
                return
            x = self.w.winfo_rootx() + 8
            y = self.w.winfo_rooty() + self.w.winfo_height() + 6
            self.top = t = tk.Toplevel(self.w)
            t.wm_overrideredirect(True)
            t.configure(bg=LINE_HI)
            tk.Label(t, text=self.text, bg=PANEL_HI, fg=TEXT, font=font(12), justify="left", wraplength=px(380),
                     padx=px(10), pady=px(6)).pack(padx=1, pady=1)
            t.wm_geometry(f"+{x}+{y}")

        def _hide(self, e=None):
            if self.job:
                self.w.after_cancel(self.job)
                self.job = None
            if self.top:
                self.top.destroy()
                self.top = None

    class HudTabs:
        """Pestañas propias (las de ttk no se dejan pintar bien): texto + subrayado del activo."""

        def __init__(self, bar, body, on_change=None, size=13):
            self.bar, self.body, self.on_change, self.size = bar, body, on_change, size
            self.tabs: list = []   # (frame, label, subrayado)
            self.cur = None

        def add(self, frame, text, tip=None):
            cell = tk.Frame(self.bar, bg=BG)
            cell.pack(side="left", padx=(0, px(8)))
            lbl = tk.Label(cell, text=text, bg=BG, fg=MUTED, font=font(self.size, DATA), padx=px(10), pady=px(8),
                           cursor="hand2")
            lbl.pack()
            line = tk.Frame(cell, bg=BG, height=px(2))
            line.pack(fill="x")
            i = len(self.tabs)
            lbl.bind("<Button-1>", lambda e: self.select(i))
            lbl.bind("<Enter>", lambda e: self._paint(i, hover=True))
            lbl.bind("<Leave>", lambda e: self._paint(i))
            if tip:
                Tip(lbl, tip)
            self.tabs.append((frame, lbl, line))
            if self.cur is None:
                self.select(0)
            else:
                self._paint(i)

        def add_hidden(self, frame):
            """Pestaña sin botón en la barra (se abre desde un link)."""
            cell = tk.Frame(self.bar, bg=BG)
            self.tabs.append((frame, tk.Label(cell), tk.Frame(cell)))

        def index(self):
            return self.cur

        def frame(self):
            return self.tabs[self.cur][0]

        def select(self, which):
            i = which if isinstance(which, int) else next(j for j, t in enumerate(self.tabs) if t[0] is which)
            if i == self.cur:
                return
            if self.cur is not None:
                self.tabs[self.cur][0].pack_forget()
            prev, self.cur = self.cur, i
            self.tabs[i][0].pack(in_=self.body, fill="both", expand=True)
            for j in range(len(self.tabs)):
                self._paint(j)
            if self.on_change and prev is not None:
                self.on_change(i)

        def _paint(self, i, hover=False):
            _f, lbl, line = self.tabs[i]
            on = i == self.cur
            lbl.configure(fg=TEXT if on or hover else MUTED, bg=BG)
            line.configure(bg=GREEN if on else BG)

    class DiskScreen(tk.Canvas):
        """La pantalla: el disco en segmentos, el estado y un número real. También es la barra de progreso
        (mode, start, stop y value, como la ttk.Progressbar que reemplaza)."""

        N = 64

        def __init__(self, parent, app):
            super().__init__(parent, height=px(96), bg=INSET, highlightthickness=1, highlightbackground=LINE, bd=0)
            self.app = app
            self._value, self._mode, self._job, self._phase, self._pend = 0, "determinate", None, 0, None
            self.bind("<Configure>", lambda e: self._draw())
            self.tag_bind("hdd", "<Button-1>", lambda e: app._pick_dest())
            self.tag_bind("hdd", "<Enter>", lambda e: super(DiskScreen, self).configure(cursor="hand2"))
            self.tag_bind("hdd", "<Leave>", lambda e: super(DiskScreen, self).configure(cursor=""))

        def __setitem__(self, k, v):
            if k == "value":
                self._value = v
                self.refresh()
            else:
                super().__setitem__(k, v)

        def __getitem__(self, k):
            return self._value if k == "value" else super().__getitem__(k)

        def configure(self, cnf=None, **kw):
            if "mode" in kw:
                self._mode = kw.pop("mode")
                self.refresh()
            kw.pop("maximum", None)
            if cnf or kw:
                return super().configure(cnf, **kw)

        config = configure

        def start(self, interval=12):
            self.stop()
            if not REDUCE_MOTION:
                self._tick(max(25, interval * 4))

        def _tick(self, ms):
            self._phase += 1
            self._job = self.after(ms, self._tick, ms)
            self._draw()

        def stop(self):
            if self._job:
                self.after_cancel(self._job)
                self._job = None
            self.refresh()

        def refresh(self):
            """Redibuja en el próximo respiro: los avisos del motor llegan de a miles."""
            if self._pend is None:
                self._pend = self.after(40, self._draw)

        def _draw(self):
            if self._pend is not None:
                self.after_cancel(self._pend)
                self._pend = None
            self.delete("all")
            w, h = self.winfo_width(), self.winfo_height()
            if w < 50:
                return
            app, m, n = self.app, px(16), self.N
            self.create_line(0, 1, w, 1, fill=LINE_HI)
            y1, y2 = px(20), h - px(17)
            by0, by1 = px(37), h - px(33)
            # arriba a la izquierda, el estado: forma + japonés + español
            jp, es, col = app._state()
            self.create_rectangle(m, y1 - px(4), m + px(8), y1 + px(4), fill=col, outline="")
            x = m + px(16)
            if jp:
                i = self.create_text(x, y1, text=jp, fill=TEXT, font=font(15, JP), anchor="w")
                x = self.bbox(i)[2] + px(8)
            self.create_text(x, y1, text=es, fill=MUTED, font=font(12, DATA), anchor="w")
            # arriba a la derecha, lo liberado en total
            i = self.create_text(w - m, y1, text=human(app._freed_total), fill=TEXT, font=font(14, DATA_B), anchor="e")
            self.create_text(self.bbox(i)[0] - px(8), y1, text="liberado", fill=FAINT, font=font(11, DATA), anchor="e")
            # los segmentos
            off, kind = T.ELEVATED, app.busy_kind
            used = app.disk[2] / app.disk[1] if app.disk and app.disk[1] else 0
            lit = round(used * n)
            if kind == "delete" and app.prog:                   # se vacían de derecha a izquierda
                i, tot = app.prog
                lit = n - int((i - 1) * n / max(1, tot))
            elif kind == "vault":
                lit = int(min(1000, self._value) * n / 1000)
            head = self._phase % (lit + 8) if kind == "analyze" and self._job and lit else None

            def color_of(i):
                if i >= lit:
                    return off
                if kind == "analyze":
                    near = head is not None and 0 <= head - i < 5
                    return OWN if near or head is None else mix(OWN, INSET, .55)
                return OWN
            segments(self, m, by0, w - m, by1, n, color_of)
            # abajo: el número real y el HDD
            d = app.dest.get()
            if not d:
                txt, col = "○ sin elegir", MUTED
            elif os.path.isdir(d):
                txt, col = "● " + fit(d, font(12, DATA), px(220)), OWN
            else:
                txt, col = "○ no está conectado", AMBER
            i = self.create_text(w - m, y2, text=txt, fill=col, font=font(12, DATA), anchor="e", tags="hdd")
            j = self.create_text(self.bbox(i)[0] - px(8), y2, text="hdd", fill=FAINT, font=font(11, DATA), anchor="e",
                                 tags="hdd")
            room = self.bbox(j)[0] - m - px(16)
            self.create_text(m, y2, text=fit(app._screen_text(), font(12, DATA), room), fill=TEXT,
                             font=font(12, DATA), anchor="w")

    class DrainBar(tk.Canvas):
        """El gesto: los segmentos de lo elegido se vacían de derecha a izquierda. left = lo que no se pudo (0 a 1)."""

        N, MS = 22, 900

        def __init__(self, parent, freed, left=0.0, animate=True):
            super().__init__(parent, height=px(92), bg=BG, highlightthickness=0, bd=0)
            self.freed, self.left = freed, min(1.0, max(0.0, left))
            self.t0 = time.monotonic() if animate and not REDUCE_MOTION else None
            self.bind("<Configure>", lambda e: self._draw())
            if self.t0:
                self.after(16, self._step)

        def _t(self):
            return 1.0 if self.t0 is None else min(1.0, (time.monotonic() - self.t0) * 1000 / self.MS)

        def _step(self):
            self._draw()
            if self._t() < 1:
                self.after(16, self._step)

        def _draw(self):
            self.delete("all")
            w, h, k = self.winfo_width(), self.winfo_height(), ease(self._t())
            if w < 20:
                return
            self.create_text(w / 2, px(24), text="−" + human(self.freed * k), fill=TEXT, font=font(34, DATA_B))
            stay = min(self.N, -int(-self.left * self.N // 1))      # cualquier resto se ve
            lit = self.N - round(k * (self.N - stay))
            segments(self, 0, h - px(34), w, h, self.N, lambda i: OWN if i < lit else T.ELEVATED, gap=3)

    class HudCheck(tk.Label):
        """Casilla ■ / □ atada a un BooleanVar."""

        def __init__(self, parent, text, var, bg=BG):
            super().__init__(parent, bg=bg, font=font(13), cursor="hand2", anchor="w")
            self.var, self.text = var, text
            self.bind("<Button-1>", lambda e: var.set(not var.get()))
            var.trace_add("write", lambda *a: self.winfo_exists() and self._paint())
            self._paint()

        def _paint(self):
            on = bool(self.var.get())
            self.configure(text=("■  " if on else "□  ") + self.text, fg=TEXT if on else MUTED)

    class HudChoice(tk.Frame):
        """Selector segmentado: una opción activa por vez, atada a un StringVar."""

        def __init__(self, parent, var, options):
            super().__init__(parent, bg=LINE, highlightthickness=1, highlightbackground=LINE)
            self.var, self.cells = var, {}
            for i, (val, label) in enumerate(options):
                cell = tk.Frame(self, bg=PANEL)
                cell.pack(side="left", padx=(0 if i == 0 else 1, 0))
                lbl = tk.Label(cell, text=label, font=font(12, DATA), padx=px(10), pady=px(5), cursor="hand2")
                lbl.pack()
                line = tk.Frame(cell, height=px(2))
                line.pack(fill="x")
                lbl.bind("<Button-1>", lambda e, v=val: var.set(v))
                self.cells[val] = (cell, lbl, line)
            var.trace_add("write", lambda *a: self.winfo_exists() and self._paint())
            self._paint()

        def _paint(self):
            for v, (cell, lbl, line) in self.cells.items():
                on = self.var.get() == v
                bg = PANEL_HI if on else PANEL
                cell.configure(bg=bg)
                lbl.configure(bg=bg, fg=TEXT if on else MUTED)
                line.configure(bg=GREEN if on else PANEL)

MAX_ROWS = 300

# colores del mapa (relleno de cada tipo de bloque). Son datos, no estados: mezclas de tokens que no son de señal
MAP_COLORS = [("media / RAW", mix(OWN, BG, .68)), ("proyecto DAW/video", mix(T.PRODUCT["retina"][0], BG, .52)),
              ("instalador / comprimido", mix(T.PRODUCT["barras"][0], BG, .55)), ("otro archivo", mix(T.TX_3, BG, .88)),
              ("carpeta (detalle chico)", mix(OWN, BG, .80)), ("archivos chicos juntos", T.INSET)]
MAP_DIR_BG = (T.INSET, T.BASE)
MAP_HEAD = 17
MAP_MAX_ITEMS = 5000


def map_fill(node) -> str:
    if node.kind == "rest":
        return MAP_COLORS[5][1]
    if node.kind == "dir":
        return MAP_COLORS[4][1]
    ext = os.path.splitext(node.name)[1].lower()
    if ext in MEDIA_EXT:
        return MAP_COLORS[0][1]
    if ext in DAW_EXT:
        return MAP_COLORS[1][1]
    if ext in INSTALLER_EXT or ext in ARCHIVE_EXT:
        return MAP_COLORS[2][1]
    return MAP_COLORS[3][1]


class TreeMapView:
    """Mapa de bloques tipo WizTree: cada rectángulo ocupa lo que ocupa en disco.
    Clic = seleccionar · doble clic = entrar a la carpeta · clic derecho / subir = volver."""

    def __init__(self, app, parent):
        self.app = app
        top = tk.Frame(parent, bg=BG)
        top.pack(fill="x", pady=(0, px(6)))
        self.b_up = app._btn(top, "▲ subir", self.up)
        self.b_up.pack(side="left")
        Tip(self.b_up, "Vuelve a la carpeta de arriba (también con clic derecho sobre el mapa).")
        self.crumb = tk.StringVar(value="")
        tk.Label(top, textvariable=self.crumb, bg=BG, fg=TEXT, font=font(11, DATA), anchor="w").pack(
            side="left", fill="x", expand=True, padx=px(10))
        self.canvas = tk.Canvas(parent, bg=BG, highlightthickness=1, highlightbackground=LINE, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        leg = tk.Frame(parent, bg=BG)
        leg.pack(fill="x", pady=(px(6), 0))
        for name, color in MAP_COLORS:
            tk.Frame(leg, bg=color, width=px(12), height=px(12), highlightthickness=1,
                     highlightbackground=LINE_HI).pack(side="left", padx=(0, px(5)))
            tk.Label(leg, text=name, bg=BG, fg=MUTED, font=font(11)).pack(side="left", padx=(0, px(12)))
        self.stack: list = []
        self.items: dict = {}
        self.sel = None
        self._job = None
        self._hl = self._sel_rect = None
        c = self.canvas
        c.bind("<Configure>", lambda e: self._schedule())
        c.bind("<Motion>", self._on_motion)
        c.bind("<Leave>", lambda e: c.coords(self._hl, -9, -9, -9, -9) if self._hl else None)
        c.bind("<Button-1>", self._on_click)
        c.bind("<Double-1>", self._on_double)
        c.bind("<Button-3>", lambda e: self.up())
        if IS_MAC:  # clic derecho en Mac: Button-2 o ctrl+clic
            c.bind("<Button-2>", lambda e: self.up())
            c.bind("<Control-Button-1>", lambda e: self.up())

    # ── datos
    def set_tree(self, node, keep_zoom=False):
        if keep_zoom and node is not None and self.stack and self.stack[0] is node:
            gone = [n for n in self.stack if n is not node and n not in self._alive(node)]
            if gone:
                self.stack = [node]
        else:
            self.stack = [node] if node is not None else []
        self.sel = None
        self._schedule()

    @staticmethod
    def _alive(root):
        out, todo = set(), [root]
        while todo:
            n = todo.pop()
            out.add(n)
            todo.extend(k for k in n.kids if k.kind == "dir")
        return out

    def up(self):
        if len(self.stack) > 1:
            self.stack.pop()
            self.sel = None
            self.redraw()

    # ── dibujo
    def _schedule(self):
        if self._job:
            self.canvas.after_cancel(self._job)
        self._job = self.canvas.after(60, self.redraw)

    def redraw(self):
        self._job = None
        c = self.canvas
        c.delete("all")
        self.items.clear()
        w, h = c.winfo_width(), c.winfo_height()
        self.app._set_btn(self.b_up, len(self.stack) > 1)
        if not self.stack:
            self.crumb.set("")
            c.create_text(w / 2, h / 2 - px(12), text="Todavía no espié nada", fill=TEXT, font=font(20, TITLE))
            c.create_text(w / 2, h / 2 + px(16), text="Analizá una carpeta en LIMPIAR y acá aparece el mapa.",
                          fill=MUTED, font=font(14))
            self._hl = self._sel_rect = None
            return
        cur = self.stack[-1]
        tot = self.stack[0].size or 1
        self.crumb.set(f"{cur.path}  ·  {human(cur.size)}  ·  {cur.size * 100 / tot:.1f}% de lo analizado"
                       + ("   (doble clic = entrar · clic derecho = subir)" if len(self.stack) == 1 else ""))
        self._count = 0
        self._draw(cur, 1, 1, w - 2, h - 2, 0, None)
        self._hl = c.create_rectangle(-9, -9, -9, -9, outline=TEXT, width=1)
        self._sel_rect = c.create_rectangle(-9, -9, -9, -9, outline=GREEN, width=px(2))
        if self.sel is not None:
            for node, box, _parent in self.items.values():
                if node is self.sel:
                    self._place(self._sel_rect, box)
                    break

    def _draw(self, node, x, y, w, h, depth, parent):
        if w < 2 or h < 2 or self._count > MAP_MAX_ITEMS:
            return
        self._count += 1
        c = self.canvas
        entry = (node, (x, y, w, h), parent)
        container = node.kind == "dir" and bool(node.kids)
        fill = MAP_DIR_BG[depth % 2] if container else map_fill(node)
        rid = c.create_rectangle(x, y, x + w, y + h, fill=fill, outline=BG if not container else LINE)
        self.items[rid] = entry
        if container:
            if w > px(34) and h > px(MAP_HEAD + 10):
                self._label(x + 3, y + 1, w - 6, f"{node.name}  {human(node.size)}", MUTED, entry)
                inner = (x + 2, y + px(MAP_HEAD), w - 4, h - px(MAP_HEAD) - 2)
            elif w > 8 and h > 8:
                inner = (x + 1, y + 1, w - 2, h - 2)
            else:
                return
            for cx, cy, cw, ch, kid in squarify([(k.size, k) for k in node.kids], *inner):
                self._draw(kid, cx, cy, cw, ch, depth + 1, node)
        elif w > px(44) and h > px(17):
            name = node.name if node.kind != "rest" else "otros (chicos)"
            self._label(x + 3, y + 2, w - 6, name, TEXT, entry)
            if h > px(34):
                self._label(x + 3, y + px(16), w - 6, human(node.size), TEXT, entry)

    def _label(self, x, y, w, text, color, entry):
        maxc = int(w / max(1, measure(font(11, DATA)).measure("0")))
        if maxc < 3:
            return
        if len(text) > maxc:
            text = text[:maxc - 1] + "…"
        tid = self.canvas.create_text(x, y, text=text, anchor="nw", fill=color, font=font(11, DATA))
        self.items[tid] = entry

    def _place(self, rect, box):
        x, y, w, h = box
        self.canvas.coords(rect, x, y, x + w, y + h)
        self.canvas.tag_raise(rect)

    def _hit(self, ev):
        ids = [i for i in self.canvas.find_overlapping(ev.x, ev.y, ev.x, ev.y) if i in self.items]
        return self.items[max(ids)] if ids else (None, None, None)

    # ── eventos
    def _on_motion(self, ev):
        node, box, _parent = self._hit(ev)
        if node is None or self._hl is None:
            return
        self._place(self._hl, box)
        tot = self.stack[0].size or 1
        if node.kind == "rest":
            txt = f"archivos chicos y carpetas menores, juntos · {human(node.size)}"
        else:
            txt = f"{node.path}  ·  {human(node.size)}  ·  {node.size * 100 / tot:.1f}%"
        self.app.map_hint.set(txt)

    def _on_click(self, ev):
        node, box, _parent = self._hit(ev)
        if node is None or node.kind == "rest" or not node.path:
            self.sel = None
            if self._sel_rect:
                self.canvas.coords(self._sel_rect, -9, -9, -9, -9)
            return
        self.sel = node
        self._place(self._sel_rect, box)
        info = self.app.path_info.setdefault(node.path, (node.size, "manual"))
        why = {"seguro": "recomendado: SEGURO", "revisar": "recomendado: REVISAR",
               "vault": "recomendado: → HDD", "sistema": "archivo de programa/sistema"}.get(info[1], "")
        self.app.map_hint.set(f"selección: {human(node.size)}  ·  {node.path}" + (f"  ·  {why}" if why else ""))

    def _on_double(self, ev):
        node, _box, parent = self._hit(ev)
        if node is None:
            return
        if not (node.kind == "dir" and node.kids):  # archivo / bloque suelto: entro a su carpeta
            node = parent
        if node is not None and node is not self.stack[-1]:
            self.stack.append(node)
            self.sel = None
            self.redraw()


CARD_DEFAULT = {"seguro": True, "revisar": False, "vault": True}
WRAP = 640          # ancho de la columna central de cada paso
RULE_TXT = ("regla #1: nada se borra sin tu OK · lo que va al HDD se verifica con SHA-256 antes de borrar "
            "el original · todo queda anotado en un log")
# pasos de cada pestaña: (cuántos puntitos se ven, último índice que es "listo")
STEPS = {"clean": 3, "keep": 3, "auto": 2}
AUTO_EXTRA = {"limpieza": "En automático nunca vacía la papelera (es tu red de seguridad). Las caches "
                          f"usadas en los últimos {CACHE_QUIET_DAYS} días se saltean, por si VS Code o un proyecto "
                          "está abierto.",
              "sesiones": "Si el HDD no está conectado a esa hora, no hace nada. Si algo da un aviso (OneDrive, "
                          "mismo disco), ese elemento se saltea."}


class App:
    """La ventana. Cada pestaña es un asistente: un paso por pantalla, una pregunta y un botón principal."""

    def __init__(self, root, dnd_files=None):
        self.root = root
        setup_ui(root)
        self.q: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None
        self.cfg = load_config()
        self.sources: list[str] = []        # lo que elegiste a mano para el HDD
        self._saved_sources = None
        self.dnd_files = dnd_files
        self.dest = tk.StringVar(value=self.cfg.get("dest", ""))
        self.mode = tk.StringVar(value=MODE_BACKUP)    # borrar originales se elige cada vez, no se recuerda
        self.age = tk.StringVar(value=self.cfg.get("age", AGE_OPTIONS[0][0]))
        self.full_path = tk.BooleanVar(value=self.cfg.get("full_path", False))
        self.an_root = tk.StringVar(value=self.cfg.get("an_root", str(Path.home())))
        self.status = tk.StringVar(value="listo.")
        self.stats_txt = tk.StringVar(value="")
        self.last_msg = tk.StringVar(value="")
        self.an_hint = tk.StringVar(value="")
        self.map_hint = tk.StringVar(value="clic = seleccionar · doble clic = entrar · clic derecho = subir")
        self.ex_view = tk.StringVar(value="mapa")
        self.report: Report | None = None
        self.iid_paths: dict = {}
        self.iid_hint: dict = {}
        self.path_info: dict = {}   # ruta -> (tamaño, safety)
        self.cards_on: dict = dict(self.cfg.get("cards", {}))
        self.disk = None            # (drive, total, used, free) del disco analizado
        self._is_busy = False
        self.busy_kind = None       # analyze | delete | vault
        self._freed_total = 0
        self.step = {"clean": 0, "keep": 0, "auto": 0}
        self.view: dict = {}
        self.result: dict = {}      # clean / keep -> resultado de la última corrida
        self.show_opts = False
        self.prog = None            # (actual, total) de lo que se está borrando
        self.prog_num = tk.StringVar(value="")
        self.flash = ""             # cómo terminó lo último: listo | aviso | error
        self.an_error = ""          # por qué falló el último análisis y qué hacer
        self._plan_bytes = 0
        self._gesture = False       # el vaciado se anima una sola vez
        self.sound_txt = tk.StringVar()
        self.auto_sel = "limpieza"
        saved = self.cfg.get("auto", {})
        self.auto_vars = {k: (tk.StringVar(value=saved.get(k, {}).get("when", AUTO_DEFAULTS[k][0])),
                              tk.StringVar(value=saved.get(k, {}).get("hour", AUTO_DEFAULTS[k][1])))
                          for k in PRESETS}
        self._enter = None          # acción del botón principal (tecla Enter)
        self._last_render = 0.0
        for var in (self.mode, self.age):  # cambiar una opción re-dibuja el paso de confirmar
            var.trace_add("write", lambda *a: self.step["keep"] == 2 and not self._is_busy
                          and self.root.after_idle(lambda: self._render("keep")))

        root.title(APP_NAME)
        try:  # icono: junto al .py, o dentro del EXE de PyInstaller
            if IS_WIN:
                root.iconbitmap(default=str(asset("limpiaguarda.ico")))
            elif not getattr(sys, "frozen", False):  # la .app de Mac ya trae su icono en el Dock
                self._icon = tk.PhotoImage(file=str(asset("limpiaguarda.png")))
                root.iconphoto(True, self._icon)
        except Exception:  # noqa: BLE001
            pass
        root.configure(bg=BG)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()   # menos el título y la barra de tareas
        w, h = min(px(1040), sw - px(24)), min(px(800), sh - px(84))
        root.geometry(f"{w}x{h}")
        root.minsize(min(px(820), w), min(px(600), h))
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._style()
        self._build()
        self._paint_sound()
        self._refresh_disk()
        self._blink()
        self.root.after(80, self._poll)

    # ── estilo
    def _style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure("Vault.Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                    rowheight=px(26), font=font(12, DATA), borderwidth=0)
        s.configure("Vault.Treeview.Heading", background=BG, foreground=MUTED, font=font(11, DATA),
                    relief="flat", borderwidth=0, padding=(px(6), px(4)))
        s.map("Vault.Treeview.Heading", background=[("active", PANEL)])
        s.map("Vault.Treeview", background=[("selected", LINE_HI)], foreground=[("selected", TEXT)])
        s.layout("Vault.Treeview", [("Vault.Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Vault.Vertical.TScrollbar", background=PANEL_HI, troughcolor=BG, bordercolor=BG,
                    arrowcolor=MUTED, lightcolor=PANEL_HI, darkcolor=PANEL_HI, gripcount=0)
        s.map("Vault.Vertical.TScrollbar", background=[("disabled", PANEL), ("active", LINE_HI)])
        s.configure("Vault.TCombobox", fieldbackground=INSET, background=PANEL, foreground=TEXT,
                    arrowcolor=MUTED, arrowsize=px(14), bordercolor=LINE_HI, lightcolor=INSET, darkcolor=INSET,
                    padding=px(5))
        s.map("Vault.TCombobox", fieldbackground=[("readonly", INSET)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", INSET)], selectforeground=[("readonly", TEXT)])
        self.root.option_add("*TCombobox*Listbox.background", PANEL)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", LINE_HI)
        self.root.option_add("*TCombobox*Listbox.selectForeground", TEXT)
        self.root.option_add("*TCombobox*Listbox.font", font(13, DATA))

    # ── piezas chicas
    def _btn(self, parent, text, cmd, accent=False, danger=False, color=None, big=False, tip=None):
        if color or accent:
            bg, fg = (color or GREEN), BG
        else:
            bg, fg = PANEL, (RED if danger else TEXT)
        b = FlatButton(parent, text=text, command=cmd, font=font(16 if big else 12, DATA_B),
                       bg=bg, fg=fg, activebackground=RED if danger else TEXT, activeforeground=BG,
                       height=48 if big else T.SIZE_CONTROL, padx=40 if big else 14, cursor="hand2",
                       highlightbackground=RED if danger else (color or LINE_HI))
        b._colors = (bg, fg)
        b._border = RED if danger else (color or LINE_HI)
        if tip:
            Tip(b, tip)
        return b

    @staticmethod
    def _set_btn(b, on):
        bg, fg = b._colors
        b.configure(state="normal" if on else "disabled", bg=bg if on else PANEL, fg=fg if on else FAINT,
                    highlightbackground=getattr(b, "_border", LINE_HI) if on else LINE)

    def _label(self, parent, text=None, color=MUTED, size=12, kind=READ, var=None, bg=BG):
        return tk.Label(parent, text=text, textvariable=var, bg=bg, fg=color,
                        font=font(size, kind), anchor="w", justify="left")

    def _q(self, p, text, color=TEXT):
        """La pregunta grande de cada paso."""
        tk.Label(p, text=text, bg=BG, fg=color, font=font(26, TITLE), wraplength=px(WRAP),
                 justify="center").pack(pady=(0, px(8)))

    def _q_num(self, p, before, num, after, color=TEXT):
        """Pregunta con un número grande resaltado en el medio."""
        row = tk.Frame(p, bg=BG)
        row.pack(pady=(0, px(8)))
        for txt, col, f in ((before, TEXT, font(24, TITLE)), (num, color, font(30, DATA_B)),
                            (after, TEXT, font(24, TITLE))):
            if txt:
                tk.Label(row, text=txt, bg=BG, fg=col, font=f).pack(side="left")

    def _sub(self, p, text, color=MUTED, var=None, kind=READ, size=14):
        tk.Label(p, text=text, textvariable=var, bg=BG, fg=color, font=font(size, kind), wraplength=px(WRAP),
                 justify="center").pack(pady=(0, px(12)))

    def _note(self, p, text, color):
        """Aviso (ámbar) o error (rojo): siempre con forma y texto además del color."""
        tk.Label(p, text=text if text[:1] in "⚠✕" else ("✕ " if color == RED else "⚠ ") + text, bg=BG, fg=color,
                 font=font(13), wraplength=px(WRAP)).pack(pady=(0, px(6)))

    def _primary(self, p, text, cmd, color=GREEN, enabled=True, enter=True):
        """Botón principal del paso. enter=False para lo que borra o mueve: eso solo se hace con un clic."""
        b = self._btn(p, text, cmd, color=color, big=True)
        b.pack(pady=(px(16), 0))
        if not enabled:
            self._set_btn(b, False)
        elif enter:
            self._enter = cmd
        return b

    def _link(self, p, text, cmd, color=MUTED, pack=True):
        lbl = tk.Label(p, text=text, bg=BG, fg=color, font=font(12, DATA, underline=True), cursor="hand2")
        lbl.bind("<Button-1>", lambda e: cmd())
        lbl.bind("<Enter>", lambda e: lbl.configure(fg=TEXT))
        lbl.bind("<Leave>", lambda e: lbl.configure(fg=color))
        if pack:
            lbl.pack(pady=(px(10), 0))
        return lbl

    def _log_link(self, p):
        return self._link(p, "ver el log ›", lambda: self.nb.select(self.tab_log))

    def _pathbox(self, p, var, cmd, placeholder="sin elegir"):
        txt = var.get() or placeholder
        lbl = tk.Label(p, text=fit(txt, font(13, DATA), px(WRAP - 40)), bg=INSET, fg=TEXT if var.get() else MUTED,
                       font=font(13, DATA), anchor="w", padx=px(14), pady=px(9), highlightthickness=1,
                       highlightbackground=LINE_HI, cursor="hand2")
        lbl.pack(fill="x", pady=(px(4), 0))
        lbl.bind("<Button-1>", lambda e: cmd())
        lbl.bind("<Enter>", lambda e: lbl.configure(highlightbackground=TEXT))
        lbl.bind("<Leave>", lambda e: lbl.configure(highlightbackground=LINE_HI))
        return lbl

    def _row(self, p, on, title, size, color, cmd, note="", extra=None, note_color=None):
        """Línea de una lista con casilla: un clic la prende o la apaga."""
        tk.Frame(p, bg=LINE, height=1).pack(fill="x")
        r = tk.Frame(p, bg=BG, cursor="hand2" if cmd else "")
        r.pack(fill="x")
        chk = tk.Label(r, text="■" if on else "□", bg=BG, fg=GREEN if on else MUTED, font=font(14, DATA), width=2)
        chk.pack(side="left", padx=(px(2), px(6)), pady=px(5))
        t = tk.Label(r, text=title, bg=BG, fg=TEXT if on else MUTED, font=font(14), anchor="w")
        t.pack(side="left")
        ws = [r, chk, t]
        if note:
            n = tk.Label(r, text=note, bg=BG, fg=note_color or FAINT, font=font(11, DATA))
            n.pack(side="left", padx=(px(8), 0))
            ws.append(n)
        s = tk.Label(r, text=size, bg=BG, fg=color if on else MUTED, font=font(13, DATA_B))
        s.pack(side="right", padx=(0, px(4)))
        ws.append(s)
        if extra:
            extra(r)
        if cmd:
            for w in ws:
                w.bind("<Button-1>", lambda e: cmd())
                w.bind("<Enter>", lambda e: [x.configure(bg=PANEL_HI) for x in ws])
                w.bind("<Leave>", lambda e: [x.configure(bg=BG) for x in ws])
        return r

    # ── armado de la ventana
    def _build(self):
        pad = px(24)
        self.headc = tk.Canvas(self.root, height=px(T.SIZE_PLATE), bg=PANEL, highlightthickness=0)
        self.headc.pack(fill="x")
        self.headc.bind("<Configure>", lambda e: self._draw_head())
        tk.Frame(self.root, bg=LINE, height=1).pack(fill="x")
        self.bar = DiskScreen(self.root, self)
        self.bar.pack(fill="x", padx=pad, pady=(px(12), px(4)))

        nav = tk.Frame(self.root, bg=BG)
        nav.pack(fill="x", padx=px(14))
        tk.Frame(self.root, bg=LINE, height=1).pack(fill="x", padx=pad)
        self.signc = tk.Canvas(self.root, height=px(T.SIZE_FOOT), bg=PANEL, highlightthickness=0)
        self.signc.pack(side="bottom", fill="x")
        self.signc.bind("<Configure>", lambda e: self._draw_sign())
        tk.Frame(self.root, bg=LINE, height=1).pack(side="bottom", fill="x")
        foot = tk.Frame(self.root, bg=BG)
        foot.pack(side="bottom", fill="x", padx=pad, pady=(0, px(4)))
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=pad)

        self.tab_clean, self.tab_keep, self.tab_ex, self.tab_auto, self.tab_log = (
            tk.Frame(body, bg=BG) for _ in range(5))
        self.nb = HudTabs(nav, body, on_change=self._on_tab)
        for tab, txt, tip in ((self.tab_clean, "limpiar", "Analizá y borrá lo que sobra.  [Ctrl+1]"),
                              (self.tab_keep, "backup", "Mandá al disco externo lo que no usás.  [Ctrl+2]"),
                              (self.tab_ex, "explorar", "Mapa y listas completas, para mirar a fondo.  [Ctrl+3]"),
                              (self.tab_auto, "auto", "Limpieza y guardado programados.  [Ctrl+4]")):
            self.nb.add(tab, txt, tip)
        self.nb.add_hidden(self.tab_log)
        log_link = self._link(nav, "log", lambda: self.nb.select(self.tab_log), pack=False)
        log_link.pack(side="right", padx=(px(12), px(10)))
        snd = self._link(nav, "", self._toggle_sound, pack=False)
        snd.pack(side="right")
        snd.configure(textvariable=self.sound_txt)
        Tip(snd, "El tono que suena al terminar un análisis, una limpieza o un guardado.")

        for key, tab in (("clean", self.tab_clean), ("keep", self.tab_keep), ("auto", self.tab_auto)):
            self._stepview(tab, key)
        self._build_explore(self.tab_ex)
        self._build_log(self.tab_log)

        self.last_lbl = tk.Label(foot, textvariable=self.last_msg, bg=BG, fg=MUTED, font=font(11, DATA), anchor="w",
                                 cursor="hand2")
        self.last_lbl.pack(fill="x")
        self.last_lbl.bind("<Button-1>", lambda e: self.nb.select(self.tab_log))
        for var in (self.status, self.stats_txt):
            var.trace_add("write", lambda *a: self.bar.refresh())

        for i, tab in enumerate((self.tab_clean, self.tab_keep, self.tab_ex, self.tab_auto), start=1):
            self.root.bind(f"<Control-Key-{i}>", lambda e, t=tab: self.nb.select(t))
            if IS_MAC:
                self.root.bind(f"<Command-Key-{i}>", lambda e, t=tab: self.nb.select(t))
        self.root.bind("<Return>", self._on_enter)
        self.root.bind("<Escape>", lambda e: self._esc())
        self.root.bind("<F5>", lambda e: None if self._is_busy else (self.nb.select(self.tab_clean), self._analyze()))
        self.root.bind("<MouseWheel>", self._on_wheel)

        self._write("ok", f"{APP_NAME} {VERSION} en línea. {RULE_TXT}.")
        last = [ln for ln in read_auto_log(40) if ln and not ln.startswith(" ")]
        if last:
            self._write("info", f"última corrida automática: {last[-1]}")
        self._freed_total = total_freed()
        for key in self.view:
            self._render(key)

    def _on_tab(self, i):
        f = self.nb.frame()
        for key, tab in (("clean", self.tab_clean), ("keep", self.tab_keep), ("auto", self.tab_auto)):
            if f is tab:
                self._render(key)
        if f not in (self.tab_clean, self.tab_keep, self.tab_auto):
            self._enter = None

    def _on_enter(self, e=None):
        """Enter avanza un paso. Nunca borra ni mueve, e ignora toques seguidos (tecla apretada)."""
        now = time.monotonic()
        if not self._enter or self._is_busy or now - self._last_render < 0.4:
            return
        self._enter()

    def _esc(self):
        if self._is_busy and self.worker:
            return self._cancel()
        for key, tab in (("clean", self.tab_clean), ("keep", self.tab_keep), ("auto", self.tab_auto)):
            if self.nb.frame() is tab and 0 < self.step[key] < STEPS[key]:
                self._go(key, self.step[key] - 1)

    # ── placa, firma y pantalla
    def _draw_head(self):
        c = self.headc
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if w < 50:
            return
        c.create_line(0, 0, w, 0, fill=LINE_HI)
        x, y = px(24), h / 2
        i = c.create_text(x, y, text=APP_NAME, fill=TEXT, font=font(20, TITLE), anchor="w")
        c.create_text(c.bbox(i)[2] + px(10), y, text=JP_PRODUCT, fill=MUTED, font=font(16, JP), anchor="w")
        rx, k = w - px(24), px(T.SIZE_LED)
        self._led_id = c.create_rectangle(rx - k, round(y - k / 2), rx, round(y - k / 2) + k, fill=self._state()[2],
                                          outline="")
        c.create_text(rx - k - px(10), y, text=f"{FAMILY} · v{VERSION}", fill=MUTED, font=font(11, DATA), anchor="e")
        self.bar.refresh()

    def _draw_sign(self):
        c = self.signc
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        c.create_text(px(24), h / 2, text=SIGNATURE, fill=FAINT, font=font(11, DATA), anchor="w")
        c.create_text(w - px(24), h / 2, text=JP_BRAND, fill=FAINT, font=font(12, JP), anchor="e")

    def _state(self):
        """(japonés, español, color) del momento. El japonés sale de los tokens y nunca va solo."""
        kind = self.busy_kind
        if kind == "analyze":
            return T.JP["analisis"], "analizando", AMBER
        if kind == "delete":
            return "", "borrando", RED
        if kind == "vault":
            return "", "guardando en el hdd", AMBER
        if self.step["clean"] == 2 and self.nb.frame() is self.tab_clean:
            return T.JP["aviso"], "aviso · confirmá antes de borrar", AMBER
        return {"listo": (T.JP["listo"], "terminado", GREEN),
                "aviso": (T.JP["aviso"], "aviso · quedó algo sin hacer", AMBER),
                "error": (T.JP["error"], "error", RED)}.get(self.flash, (T.JP["espera"], "en espera", GREEN))

    def _screen_text(self):
        """El número real que muestra la pantalla."""
        if self.busy_kind in ("analyze", "delete"):
            return self.prog_num.get()
        if self.busy_kind == "vault":
            return self.stats_txt.get()
        if not self.disk:
            return "no encuentro ese disco: conectalo o elegí otra carpeta"
        drive, total, used, free = self.disk
        return f"{volume_label(drive)}  {human(used)} usados de {human(total)} · {human(free)} libres"

    def _blink(self):
        """El LED de la placa: fijo en espera, titila mientras trabaja (salvo con movimiento reducido)."""
        led = getattr(self, "_led_id", None)
        if led:
            try:
                col = self._state()[2]
                dark = self._is_busy and not REDUCE_MOTION and self.headc.itemcget(led, "fill") == col
                self.headc.itemconfigure(led, fill=LINE_HI if dark else col)
            except tk.TclError:
                pass
        self.root.after(530, self._blink)

    # ── tono al terminar
    def _bell(self):
        if self.cfg.get("sound", True):
            self.root.bell()

    def _toggle_sound(self):
        self.cfg["sound"] = not self.cfg.get("sound", True)
        save_config(self.cfg)
        self._paint_sound()

    def _paint_sound(self):
        self.sound_txt.set("sonido: sí" if self.cfg.get("sound", True) else "sonido: no")

    def _set_total(self, tot):
        self._freed_total = tot
        self._draw_head()

    def _update_dest_txt(self):
        self._draw_head()

    def _refresh_disk(self):
        try:
            u = shutil.disk_usage(self.an_root.get())
            self.disk = (volume_of(self.an_root.get()), u.total, u.used, u.free)
        except OSError:
            self.disk = None

    # ── asistentes por pasos
    def _stepview(self, p, key):
        top = tk.Frame(p, bg=BG)
        top.pack(fill="x", pady=(px(10), 0))
        dots = tk.Canvas(top, height=px(18), width=px(360), bg=BG, highlightthickness=0)
        dots.pack(side="left")
        bottom = tk.Frame(p, bg=BG)
        bottom.pack(side="bottom", fill="x", pady=(0, px(4)))
        back = self._link(bottom, "‹ volver", lambda: self._go(key, self.step[key] - 1), pack=False)
        tk.Label(bottom, text="Enter = seguir · Esc = volver", bg=BG, fg=FAINT, font=font(11, DATA)).pack(side="right")
        stage = tk.Frame(p, bg=BG)
        stage.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(stage, style="Vault.Vertical.TScrollbar", command=lambda *a: self._scroll_stage(key, a))
        self.view[key] = dict(dots=dots, back=back, stage=stage, inner=None, off=0, sb=sb)
        stage.bind("<Configure>", lambda e: self._fit_stage(key))

    def _fit_stage(self, key):
        """Centra el paso. Si no entra (ventana chica o escala alta), lo deja correr con la rueda."""
        v = self.view[key]
        inner, stage = v["inner"], v["stage"]
        if inner is None or not inner.winfo_exists() or not v["sb"].winfo_exists():
            return
        h, rh, w = stage.winfo_height(), inner.winfo_reqheight(), stage.winfo_width()
        if h < 20:
            return
        if rh <= h:
            v["off"], y = 0, max(0, min(h - rh, round(h * .46 - rh / 2)))
            v["sb"].place_forget()
        else:
            v["off"] = max(0, min(v["off"], rh - h))
            y = -v["off"]
            v["sb"].place(relx=1, rely=0, relheight=1, anchor="ne")
            v["sb"].set(v["off"] / rh, (v["off"] + h) / rh)
            v["sb"].lift()
        inner.place(relx=0.5, x=0, y=y, rely=0, anchor="n", width=min(px(WRAP), w - px(40)))

    def _scroll_stage(self, key, a):
        v = self.view[key]
        rh = v["inner"].winfo_reqheight()
        if a[0] == "moveto":
            v["off"] = round(float(a[1]) * rh)
        else:
            v["off"] += int(a[1]) * px(40) * (4 if a[2] == "pages" else 1)
        self._fit_stage(key)

    def _on_wheel(self, e):
        for key, tab in (("clean", self.tab_clean), ("keep", self.tab_keep), ("auto", self.tab_auto)):
            if self.nb.frame() is tab and str(e.widget).startswith(str(self.view[key]["stage"])):
                self._scroll_stage(key, ("scroll", -1 if e.delta > 0 else 1, "units"))

    def _go(self, key, step):
        self.step[key] = max(0, step)
        if key == "keep" and step != 2:
            self.show_opts = False
        self._render(key)

    def _render(self, key):
        v = self.view[key]
        if v["inner"] is not None:
            v["inner"].destroy()
        if v.get("at") != self.step[key]:
            v["at"], v["off"] = self.step[key], 0
        inner = tk.Frame(v["stage"], bg=BG)
        inner.place(relx=0.5, rely=0, anchor="n", width=px(WRAP))
        v["inner"] = inner
        tab = {"clean": self.tab_clean, "keep": self.tab_keep, "auto": self.tab_auto}[key]
        visible = self.nb.frame() is tab
        self._last_render = time.monotonic()
        prev, self._enter = self._enter, None
        step = self.step[key]
        getattr(self, f"_r_{key}")(inner, step)
        if not visible:
            self._enter = prev
        inner.bind("<Configure>", lambda e: self._fit_stage(key))
        # puntitos de avance
        n = STEPS[key]
        c = v["dots"]
        c.delete("all")
        for i in range(n):
            col = GREEN if i == step else (MUTED if i < step or step >= n else LINE_HI)
            c.create_rectangle(px(i * 34), px(8), px(i * 34) + px(26), px(11), fill=col, outline="")
        c.create_text(px(n * 34 + 6), px(9), text=f"paso {step + 1} de {n}" if step < n else ("en curso" if self._is_busy else "listo"), fill=MUTED,
                      font=font(11, DATA), anchor="w")
        if 0 < step < n and not self._is_busy:
            v["back"].pack(side="left")
        else:
            v["back"].pack_forget()
        self._draw_head()

    def _rerender(self):
        for key in self.view:
            self._render(key)

    # ── LIMPIAR
    def _clean_recs(self):
        return [r for r in (self.report.recs if self.report else []) if r.action != "vault"]

    def _clean_plan(self):
        paths = []
        for rec in self._clean_recs():
            if self._card_on(rec):
                paths += [i.path for i in self._card_items(rec)[0]]
        return paths

    def _r_clean(self, f, step):
        if self.busy_kind == "analyze":
            self._q(f, "Analizando")
            self._big_num(f)
            self._sub(f, "Solo miro: no toco nada.")
            self._sub(f, "", var=self.status, kind=DATA, size=11)
            self._link(f, "cancelar", self._cancel)
            return
        if step == 0:
            self._q(f, "¿Qué querés revisar?")
            self._sub(f, "Tu usuario, una carpeta o un disco entero. Solo miro: no toco nada.")
            box = self._pathbox(f, self.an_root, self._pick_an_root)
            if self.dnd_files:
                try:
                    box.drop_target_register(self.dnd_files)
                    box.dnd_bind("<<Drop>>", self._on_root_drop)
                except Exception:  # noqa: BLE001
                    pass
            if self.an_error:
                tk.Frame(f, bg=BG, height=px(12)).pack()
                self._note(f, self.an_error, RED)
                self._log_link(f)
            elif not os.path.isdir(self.an_root.get()):
                tk.Frame(f, bg=BG, height=px(12)).pack()
                self._note(f, "Esa carpeta no está. Conectá el disco o elegí otra.", RED)
            self._primary(f, "analizar", self._analyze)
            links = tk.Frame(f, bg=BG)
            links.pack()
            self._link(links, "cambiar carpeta", self._pick_an_root, pack=False).pack(
                side="left", padx=px(10), pady=(px(12), 0))
            if self.report and _norm(self.report.root) == _norm(self.an_root.get()):
                self._link(links, "ver el último análisis ›", lambda: self._go("clean", 1), pack=False).pack(
                    side="left", padx=px(10), pady=(px(12), 0))
        elif step == 1:
            recs = self._clean_recs()
            if not recs:
                self._q(f, "✔ No hay nada para limpiar")
                self._sub(f, "Tan ordenado que da sospecha.")
                self._sub(f, self.an_root.get(), kind=DATA, size=12)
                self._link(f, "volver a analizar", self._analyze)
                return
            total = self._totals()[0]
            self._q_num(f, "Encontré ", human(total), " para borrar" if total else "", TEXT if total else MUTED)
            self._sub(f, "Ya viene elegido lo seguro. Tocá una línea para sacarla o sumarla.")
            box = tk.Frame(f, bg=BG)
            box.pack(fill="x")
            for rec in sorted(recs, key=lambda r: r.safety != "seguro"):
                items, skipped = self._card_items(rec)
                note = "⚠ revisar" if rec.safety == "revisar" else (f"{skipped} en uso" if skipped else "")
                self._row(box, self._card_on(rec), rec.title, human(sum(i.size for i in items)),
                          TEXT, lambda k=rec.key: self._toggle_card(k), note,
                          extra=lambda r, k=rec.key: self._link(r, "ver", lambda: self._show_detail(k),
                                                                color=FAINT, pack=False).pack(side="right", padx=px(8)),
                          note_color=AMBER if rec.safety == "revisar" else None)
            tk.Frame(box, bg=LINE, height=1).pack(fill="x")
            self._primary(f, "siguiente", lambda: self._go("clean", 2), enabled=bool(total))
            self._link(f, "volver a analizar", self._analyze)
        elif step == 2:
            paths = self._clean_plan()
            size = self._totals()[0]
            self._plan_bytes = size     # lo usa el gesto del final
            self._q(f, f"¿Borro {human(size)} para siempre?")
            self._sub(f, "No pasa por la papelera, así el espacio se libera de verdad. Queda anotado en un log.")
            on = [r.title for r in self._clean_recs() if self._card_on(r)]
            self._sub(f, " · ".join(on), color=FAINT)
            for w in self._delete_warnings(paths):
                self._note(f, w, AMBER)
            self._primary(f, "sí, limpiar", lambda: self._delete_flow(paths, confirm=False, origin="clean"),
                          color=RED, enter=False)
        else:
            if self.busy_kind == "delete":
                self._q(f, "Limpiando")
                self._big_num(f)
                self._sub(f, "", var=self.status, kind=DATA, size=11)
                self._sub(f, "Esc frena. Lo que ya se borró no vuelve.", color=FAINT)
                return
            res = self.result.get("clean") or {}
            freed = res.get("freed", 0)
            self._q(f, "✔ Liberaste")
            plan = max(self._plan_bytes, freed)
            DrainBar(f, freed, left=1 - freed / plan if plan and res.get("errors") else 0.0,
                     animate=self._gesture).pack(fill="x", pady=(0, px(12)))
            if not self._is_busy and self.nb.frame() is self.tab_clean:
                self._gesture = False
            if self.disk:
                self._sub(f, f"libre en {volume_label(self.disk[0])}  {human(self.disk[3])}", kind=DATA, size=13)
            if res.get("errors"):
                n = res["errors"]
                self._note(f, f"{n} elemento{'s' if n != 1 else ''} sin borrar: en uso o sin permiso. "
                              "Cerrá el programa que lo usa y volvé a analizar.", AMBER)
                self._log_link(f)
            self._link(f, "empezar de nuevo", lambda: self._go("clean", 0))

    def _big_num(self, p):
        """El número grande mientras algo corre."""
        tk.Label(p, textvariable=self.prog_num, bg=BG, fg=TEXT, font=font(34, DATA_B)).pack(pady=(0, px(8)))

    # ── BACKUP (guardar en el HDD)
    def _keep_sugg(self):
        return [r for r in (self.report.recs if self.report else []) if r.action == "vault"]

    def _keep_plan(self):
        sugg = []
        for rec in self._keep_sugg():
            if self._card_on(rec):
                sugg += [i for i in rec.items if os.path.exists(i.path)]
        manual = [s for s in self.sources if os.path.exists(s)]
        return sugg, manual

    def _r_keep(self, f, step):
        dest = self.dest.get()
        if step == 0:
            self._q(f, "¿Dónde está tu disco externo?")
            self._sub(f, "El HDD, o una carpeta adentro (" + ("/Volumes/HDD/Guardado" if IS_MAC else "E:\\Guardado")
                      + "). Lo recuerdo para la próxima.")
            self._pathbox(f, self.dest, self._pick_dest)
            if dest and os.path.isdir(dest):
                self._primary(f, "usar este", lambda: self._go("keep", 1))
                self._link(f, "elegir otro", self._pick_dest)
            else:
                if dest:
                    tk.Frame(f, bg=BG, height=px(12)).pack()
                    self._note(f, "No está conectado. Enchufalo y volvé a esta pestaña, o elegí otro.", AMBER)
                self._primary(f, "elegir disco", lambda: self._pick_dest(then=1))
        elif step == 1:
            self._q(f, "¿Qué mando al HDD?")
            sugg = self._keep_sugg()
            self._sub(f, "Sugerencias del análisis y lo que sumes a mano." if sugg else
                      "Sumá carpetas o archivos" + (" (o arrastralos acá)." if self.dnd_files else "."))
            box = tk.Frame(f, bg=BG)
            box.pack(fill="x")
            for rec in sugg:
                self._row(box, self._card_on(rec), rec.title, human(rec.size), OWN,
                          lambda k=rec.key: self._toggle_card(k))
            for s in self.sources:
                self._row(box, True, fit(s, font(14), px(WRAP - 170)), "a mano", OWN, None,
                          extra=lambda r, s=s: self._link(r, "quitar", lambda: self._remove_source(s), color=FAINT,
                                                          pack=False).pack(side="right", padx=px(8)))
            if sugg or self.sources:
                tk.Frame(box, bg=LINE, height=1).pack(fill="x")
            if self.dnd_files:
                for w in (f, box):
                    try:
                        w.drop_target_register(self.dnd_files)
                        w.dnd_bind("<<Drop>>", self._on_drop)
                    except Exception:  # noqa: BLE001
                        pass
            links = tk.Frame(f, bg=BG)
            links.pack()
            for txt, cmd in (("+ carpeta", self._add_dir), ("+ archivos", self._add_files)):
                self._link(links, txt, cmd, color=OWN, pack=False).pack(side="left", padx=px(10), pady=(px(10), 0))
            if not self.report:
                self._link(links, "analizar para recibir sugerencias ›",
                           lambda: self.nb.select(self.tab_clean), pack=False).pack(
                    side="left", padx=px(10), pady=(px(10), 0))
            s_items, manual = self._keep_plan()
            self._primary(f, "siguiente", lambda: self._go("keep", 2), enabled=bool(s_items or manual))
        elif step == 2:
            s_items, manual = self._keep_plan()
            size = sum(i.size for i in s_items)
            move = self.mode.get() == MODE_MOVE
            verb = "Muevo" if move else "Copio"
            if s_items and manual:
                self._q_num(f, f"¿{verb} ", human(size), " + lo elegido a mano al HDD?", OWN)
            elif s_items:
                self._q_num(f, f"¿{verb} ", human(size), " al HDD?", OWN)
            else:
                self._q(f, f"¿{verb} {len(manual)} elemento{'s' if len(manual) != 1 else ''} al HDD?")
            self._sub(f, "Copio, verifico con SHA-256 y recién ahí borro el original." if move
                      else "Copio y verifico con SHA-256. No borro nada.")
            sources = [i.path for i in s_items] + manual
            same = bool(dest) and any(same_device(Path(x), Path(dest)) for x in sources)
            self._origin_option(f, move, size, bool(manual), same)
            errors, warnings = preflight(sources, dest, self.mode.get())
            for e in errors:
                self._note(f, e, RED)
            for w in warnings:
                self._note(f, w, AMBER)
            days = self._age_days()
            if days and not s_items:
                self._sub(f, f"Solo archivos sin modificar hace más de {days} días.", color=FAINT)
            self._primary(f, "mover y verificar" if move else "copiar y verificar",
                          lambda: self._do_keep(s_items, manual), enabled=not errors, enter=False)
            self._link(f, "opciones ▴" if self.show_opts else "opciones ▾", self._toggle_opts)
            if self.show_opts:
                o = tk.Frame(f, bg=BG)
                o.pack(pady=(px(12), 0))
                if not s_items:  # lo sugerido ya viene filtrado y los proyectos viajan enteros
                    HudChoice(o, self.age, [(a, a) for a, _ in AGE_OPTIONS]).pack(pady=(0, px(8)))
                HudCheck(o, "guardar con la ruta completa", self.full_path).pack()
        else:
            if self.busy_kind == "vault":
                self._q(f, "Guardando en el HDD")
                self._big_num(f)
                self._sub(f, "", var=self.stats_txt, color=TEXT, kind=DATA, size=13)
                self._sub(f, "", var=self.status, kind=DATA, size=11)
                self._link(f, "cancelar", self._cancel)
                return
            st = self.result.get("keep") or {}
            if st.get("aborted"):
                self._q(f, "No entra en el HDD")
                self._note(f, "No copié nada. Liberá lugar en el HDD, elegí otro o mandá menos cosas.", RED)
                self._link(f, "elegir otro disco", lambda: self._go("keep", 0))
                self._log_link(f)
            else:
                n = st.get("copied", 0) + st.get("already", 0)
                if n:
                    self._q_num(f, "✔ ", f"{n} archivo{'s' if n != 1 else ''}", " a salvo en el HDD", OWN)
                else:
                    self._q(f, "No se guardó nada")
                if st.get("freed"):
                    self._sub(f, f"Liberaste {human(st['freed'])} en la PC.")
                elif n and not st.get("deleted"):
                    self._sub(f, "Los originales siguen en la PC.")
                bad = st.get("errors", 0) + st.get("skipped", 0)
                if bad or st.get("cancelled"):
                    self._note(f, ("Cancelado. " if st.get("cancelled") else "") +
                               (f"{bad} quedaron en la PC (errores o salteados). Cerrá lo que los esté usando y volvé "
                                "a intentar." if bad else "Lo verificado quedó en el HDD; el resto no se tocó."), AMBER)
                    self._log_link(f)
                if st.get("log_path"):
                    tk.Frame(f, bg=BG, height=px(8)).pack()
                    self._sub(f, f"Recibo: {st['log_path']}", color=FAINT, kind=DATA, size=11)
            self._link(f, "empezar de nuevo", lambda: self._go("keep", 0))

    def _origin_option(self, p, on, size, manual, same):
        """La opción de borrar los originales: a la vista, apagada de entrada y con su consecuencia escrita."""
        box = tk.Frame(p, bg=PANEL, highlightthickness=1, highlightbackground=AMBER if on else LINE_HI, cursor="hand2")
        box.pack(fill="x", pady=(px(6), px(4)))
        chk = tk.Label(box, text="■" if on else "□", bg=PANEL, fg=GREEN if on else MUTED, font=font(16, DATA), width=2)
        chk.pack(side="left", padx=(px(8), px(4)), anchor="n", pady=px(10))
        col = tk.Frame(box, bg=PANEL)
        col.pack(side="left", fill="x", expand=True, pady=px(10))
        ttl = tk.Label(col, text="Borrar los originales después de verificar", bg=PANEL, fg=TEXT, font=font(14, SEMI),
                       anchor="w")
        ttl.pack(fill="x")
        if same:
            gain = "Ojo: parte está en el mismo disco que el destino, y eso no libera espacio."
        else:
            gain = (f"Libera {human(size)}" + (" más lo elegido a mano" if manual else "") if size
                    else "Libera espacio") + " en esta PC."
        txt = tk.Label(col, text=gain + " Cada archivo se borra solo si su copia en el HDD dio idéntica (SHA-256).",
                       bg=PANEL, fg=MUTED, font=font(13), anchor="w", justify="left", wraplength=px(WRAP - 90))
        txt.pack(fill="x")
        ws = [box, chk, col, ttl, txt]
        if on:
            w = tk.Label(col, text="⚠ La única copia va a quedar en el HDD.", bg=PANEL, fg=AMBER, font=font(13),
                         anchor="w")
            w.pack(fill="x")
            ws.append(w)
        for w in ws:
            w.bind("<Button-1>", lambda e: self.mode.set(MODE_BACKUP if on else MODE_MOVE))
        self.origin_box = box

    def _toggle_opts(self):
        self.show_opts = not self.show_opts
        self._render("keep")

    def _do_keep(self, s_items, manual):
        if s_items:
            self.full_path.set(True)
            if self._age_days():
                self.age.set(AGE_OPTIONS[0][0])
                self._write("info", "filtro puesto en 'todo': lo sugerido ya está filtrado por antigüedad y los "
                                    "proyectos tienen que viajar enteros.")
        self._saved_sources = list(self.sources)
        self.sources = [i.path for i in s_items] + [m for m in manual if m not in {i.path for i in s_items}]
        if not self._run(confirm=False):
            self.sources, self._saved_sources = self._saved_sources, None

    # ── EXPLORAR
    def _build_explore(self, p):
        top = tk.Frame(p, bg=BG)
        top.pack(fill="x", pady=(px(12), px(8)))
        HudChoice(top, self.ex_view, [("mapa", "mapa"), ("rec", "recomendado"), ("files", "archivos pesados"),
                                      ("dirs", "carpetas")]).pack(side="left")
        self.ex_summary = tk.Label(top, text="", bg=BG, fg=MUTED, font=font(11, DATA), anchor="e")
        self.ex_summary.pack(side="right")
        arow = tk.Frame(p, bg=BG)
        arow.pack(side="bottom", fill="x", pady=(px(8), px(8)))
        self.b_send = self._btn(arow, "sumar a backup", lambda: self._send_paths(self._ex_paths()),
                                tip="Suma la selección a BACKUP.")
        self.b_send.pack(side="left")
        self.b_del = self._btn(arow, "borrar", lambda: self._delete_flow(self._ex_paths()), danger=True,
                               tip="Borra para siempre lo seleccionado. Pide confirmación y deja log.")
        self.b_del.pack(side="left", padx=px(8))
        self._btn(arow, "abrir ubicación", lambda: self._open_paths(self._ex_paths())).pack(side="left")
        self.ex_hint = tk.Label(p, text="", bg=BG, fg=MUTED, font=font(11, DATA), anchor="w", justify="left")
        self.ex_hint.pack(side="bottom", fill="x", pady=(px(6), 0))
        body = tk.Frame(p, bg=BG)
        body.pack(fill="both", expand=True)
        self.ex_frames = {k: tk.Frame(body, bg=BG) for k in ("mapa", "rec", "files", "dirs")}
        self.map = TreeMapView(self, self.ex_frames["mapa"])
        self.t_rec = self._tree(self.ex_frames["rec"], [("size", "tamaño", 100, "e"), ("count", "ítems", 70, "e")],
                                "tree headings", "categoría / ruta")
        self.t_files = self._tree(self.ex_frames["files"], [("size", "tamaño", 100, "e"),
                                                            ("age", "sin tocar", 100, "e"),
                                                            ("path", "ruta", 600, "w")], "headings")
        self.t_dirs = self._tree(self.ex_frames["dirs"], [("size", "tamaño", 110, "e"), ("pct", "%", 60, "e")],
                                 "tree headings", "carpeta")
        self.trees = {"rec": self.t_rec, "files": self.t_files, "dirs": self.t_dirs}
        self.ex_empty = tk.Label(body, bg=PANEL, fg=MUTED, font=font(14), justify="center")
        self.ex_view.trace_add("write", lambda *a: self._show_ex())
        self.map_hint.trace_add("write", lambda *a: self.ex_view.get() == "mapa"
                                and self.ex_hint.configure(text=self.map_hint.get()))
        self.an_hint.trace_add("write", lambda *a: self.ex_view.get() != "mapa"
                               and self.ex_hint.configure(text=self.an_hint.get()))
        self._show_ex()

    def _show_ex(self):
        v = self.ex_view.get()
        for k, fr in self.ex_frames.items():
            if k == v:
                fr.pack(fill="both", expand=True)
            else:
                fr.pack_forget()
        if not self.report:
            self.ex_hint.configure(text="Todavía no hay análisis: arrancá en LIMPIAR (o apretá F5).")
        elif v == "mapa":
            self.ex_hint.configure(text=self.map_hint.get())
        else:
            self.ex_hint.configure(text="seleccioná algo (Ctrl o Shift para varias) · doble clic abre la ubicación")
        if v != "mapa" and not (self.report and {"rec": self.report.recs, "files": self.report.top_files,
                                                 "dirs": self.report.top_dirs}[v]):
            self.ex_empty.configure(text="Nada por acá. Buena señal." if self.report else
                                    "Todavía no espié nada.\nAnalizá una carpeta en LIMPIAR y vuelvo con la lista.")
            self.ex_empty.place(relx=.5, rely=.5, anchor="center")
            self.ex_empty.lift()
        else:
            self.ex_empty.place_forget()

    def _ex_paths(self):
        if self.ex_view.get() == "mapa":
            return self._map_paths()
        return self._selected_paths(self.trees[self.ex_view.get()])

    def _show_detail(self, key):
        self.nb.select(self.tab_ex)
        self.ex_view.set("rec")
        iid = f"r:{key}"
        if self.t_rec.exists(iid):
            self.t_rec.item(iid, open=True)
            self.t_rec.selection_set(iid)
            self.t_rec.see(iid)

    def _tree(self, parent, cols, show, tree_head=None):
        fr = tk.Frame(parent, bg=PANEL, highlightthickness=1, highlightbackground=LINE)
        fr.pack(fill="both", expand=True)
        t = ttk.Treeview(fr, columns=[c[0] for c in cols], show=show, style="Vault.Treeview", selectmode="extended")
        if "tree" in show:
            t.heading("#0", text=tree_head or "", anchor="w")
            t.column("#0", width=px(560), stretch=True)
        for cid, head, w, anchor in cols:
            t.heading(cid, text=head, anchor=anchor)
            t.column(cid, width=px(w), anchor=anchor, stretch=(cid == "path"))
        sb = ttk.Scrollbar(fr, orient="vertical", command=t.yview, style="Vault.Vertical.TScrollbar")
        t.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        t.pack(side="left", fill="both", expand=True)
        for tag, color in (("seguro", TEXT), ("revisar", AMBER), ("vault", OWN), ("muted", FAINT), ("item", TEXT)):
            t.tag_configure(tag, foreground=color)
        t.bind("<<TreeviewSelect>>", self._on_select)
        t.bind("<Double-1>", lambda e, t=t: self._open_paths(self._selected_paths(t)))
        return t

    # ── AUTO
    def _r_auto(self, f, step):
        if not (IS_WIN or IS_MAC):
            self._q(f, "Las tareas programadas andan solo en Windows y Mac.", MUTED)
            return
        saved = self.cfg.get("auto", {})
        if step == 0:
            self._q(f, "¿Qué querés que haga solo?")
            self._sub(f, f"Corre con {SCHEDULER}, aunque la app esté cerrada.")
            box = tk.Frame(f, bg=BG)
            box.pack(fill="x")
            for key, pr in PRESETS.items():
                info = saved.get(key)
                on = task_exists(key)
                note = (f"● {info['when']} a las {info['hour']}" if on and info else
                        "● programado" if on else "○ no programado")
                self._row(box, on, pr["title"], note, TEXT,
                          lambda k=key: (setattr(self, "auto_sel", k), self._go("auto", 1)))
            tk.Frame(box, bg=LINE, height=1).pack(fill="x")
            self._link(f, "últimas corridas ›", lambda: self._go("auto", 3))
        elif step == 1:
            key = self.auto_sel
            pr = PRESETS[key]
            self._q(f, f"{pr['title']}: ¿cuándo?")
            row = tk.Frame(f, bg=BG)
            row.pack(pady=(px(4), px(14)))
            when, hour = self.auto_vars[key]
            ttk.Combobox(row, textvariable=when, values=[w for w, _ in WHEN_OPTIONS], state="readonly",
                         width=22, style="Vault.TCombobox", font=font(13, DATA)).pack(side="left")
            tk.Label(row, text="a las", bg=BG, fg=TEXT, font=font(14)).pack(side="left", padx=px(8))
            ttk.Combobox(row, textvariable=hour, values=HOURS, state="readonly", width=6,
                         style="Vault.TCombobox", font=font(13, DATA)).pack(side="left")
            self._sub(f, f"Analiza {self.an_root.get()}" + (f" → {self.dest.get() or 'HDD sin elegir'}"
                                                             if pr["action"] == "vault" else ""), color=TEXT,
                      kind=DATA, size=13)
            self._sub(f, pr["desc"].replace("[SEGURO]", "seguro") + " " + AUTO_EXTRA[key])
            self._primary(f, "programar", lambda: self._schedule(key))
            if task_exists(key):
                links = tk.Frame(f, bg=BG)
                links.pack()
                self._link(links, "quitar", lambda: self._unschedule(key), pack=False).pack(
                    side="left", padx=px(10), pady=(px(12), 0))
                self._link(links, "probar ahora", lambda: self._run_task_now(key), pack=False).pack(
                    side="left", padx=px(10), pady=(px(12), 0))
        elif step == 2:
            key = self.auto_sel
            info = saved.get(key, {})
            self._q(f, "✔ Programado")
            self._sub(f, f"{PRESETS[key]['title']} · {info.get('when', '')} a las {info.get('hour', '')}", color=TEXT,
                      kind=DATA, size=13)
            self._sub(f, AUTO_EXTRA[key])
            self._link(f, "listo", lambda: self._go("auto", 0))
        else:
            self._q(f, "Últimas corridas")
            txt = tk.Text(f, height=12, bg=INSET, fg=TEXT, font=font(12, DATA), relief="flat", wrap="word",
                          highlightthickness=1, highlightbackground=LINE, padx=px(10), pady=px(8))
            txt.pack(fill="x")
            txt.insert("end", "\n".join(read_auto_log()) or "Todavía no corrió ninguna tarea. Duermen la siesta.")
            txt.see("end")
            txt.configure(state="disabled")
            self._link(f, "‹ volver", lambda: self._go("auto", 0))

    def _schedule(self, key):
        pr = PRESETS[key]
        root = self.an_root.get()
        dest = self.dest.get() if pr["action"] == "vault" else ""
        if not os.path.isdir(root):
            return messagebox.showerror(APP_NAME, f"La carpeta a analizar no existe:\n{root}")
        if pr["action"] == "vault":
            if not dest:
                return messagebox.showerror(APP_NAME, "Elegí primero el HDD (en BACKUP, o arriba a la derecha).")
            if is_inside(dest, root) or is_inside(root, dest):
                return messagebox.showerror(APP_NAME, "El destino en el HDD no puede estar adentro de la carpeta "
                                                      "analizada (ni al revés).")
        when, hour = (v.get() for v in self.auto_vars[key])
        try:
            ok, msg = schedule_task(key, when, hour, root, dest)
        except OSError as e:
            ok, msg = False, str(e)
        if not ok:
            self._write("err", f"no pude programar «{pr['title']}»: {msg}")
            return messagebox.showerror(APP_NAME, f"{OS_NAME} no aceptó la tarea:\n\n{msg}")
        self.cfg.setdefault("auto", {})[key] = dict(when=when, hour=hour, root=root, dest=dest)
        save_config(self.cfg)
        self._write("ok", f"programado: {pr['title']} · {when} a las {hour} · {root}" + (f" → {dest}" if dest else ""))
        self._go("auto", 2)

    def _unschedule(self, key):
        pr = PRESETS[key]
        if not messagebox.askyesno(APP_NAME, f"¿Saco «{pr['title']}» de las tareas programadas?"):
            return
        ok, msg = unschedule_task(key)
        self.cfg.get("auto", {}).pop(key, None)
        save_config(self.cfg)
        self._write("ok" if ok else "err", f"«{pr['title']}» ya no está programado" if ok else f"no pude quitarlo: {msg}")
        self._go("auto", 0)

    def _run_task_now(self, key):
        pr = PRESETS[key]
        if not messagebox.askyesno(APP_NAME, f"Corro «{pr['title']}» ya mismo, en segundo plano y SIN PREGUNTAR "
                                             f"más (igual que cuando la dispara {OS_NAME}).\n\n¿Dale?", icon="warning"):
            return
        ok, msg = run_task_now(key)
        self._write("ok" if ok else "err", f"«{pr['title']}» lanzada. El resultado aparece en «últimas corridas» "
                                           "cuando termine." if ok else f"no pude lanzarla: {msg}")

    # ── LOG
    def _build_log(self, p):
        top = tk.Frame(p, bg=BG)
        top.pack(fill="x", pady=(px(12), px(8)))
        tk.Label(top, text="Log de esta sesión", bg=BG, fg=TEXT, font=font(18, TITLE)).pack(side="left")
        self._link(top, "logs del hdd", self._open_logs, pack=False).pack(side="right", padx=(px(12), 0))
        self._link(top, "logs de borrado", lambda: open_folder(str(DELETE_LOG_DIR)) if DELETE_LOG_DIR.is_dir()
                   else messagebox.showinfo(APP_NAME, "Todavía no hay logs."), pack=False).pack(side="right")
        fr = tk.Frame(p, bg=BG)
        fr.pack(fill="both", expand=True, pady=(0, px(8)))
        self.log = tk.Text(fr, bg=INSET, fg=TEXT, font=font(12, DATA), relief="flat", wrap="word",
                           highlightthickness=1, highlightbackground=LINE, insertbackground=GREEN,
                           padx=px(12), pady=px(10), state="disabled", spacing1=2)
        sb = ttk.Scrollbar(fr, command=self.log.yview, style="Vault.Vertical.TScrollbar")
        self.log.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)
        for tag, color in (("info", MUTED), ("ok", TEXT), ("warn", AMBER), ("err", RED), ("time", FAINT)):
            self.log.tag_configure(tag, foreground=color)

    # ── tarjetas (categorías del análisis)
    def _card_on(self, rec):
        return self.cards_on.get(rec.key, CARD_DEFAULT[rec.safety])

    def _card_items(self, rec):
        """Lo que la categoría realmente toca: las caches en uso quedan afuera."""
        if rec.key != "cache":
            return rec.items, 0
        cut = time.time() - CACHE_QUIET_DAYS * DAY
        keep = [i for i in rec.items if i.mtime <= cut]
        return keep, len(rec.items) - len(keep)

    def _totals(self, same_drive=False):
        clean = keep = 0
        if not self.report:
            return 0, 0
        drive = self.disk[0] if (same_drive and self.disk) else None
        for rec in self.report.recs:
            if not self._card_on(rec):
                continue
            for it in self._card_items(rec)[0]:
                if drive and it.path != BIN_PATH and volume_of(it.path) != drive:
                    continue
                if rec.action == "vault":
                    keep += it.size
                else:
                    clean += it.size
        return clean, keep

    def _toggle_card(self, key):
        if self._is_busy or not self.report:
            return
        rec = next((r for r in self.report.recs if r.key == key), None)
        if not rec:
            return
        self.cards_on[key] = not self._card_on(rec)
        self.cfg["cards"] = self.cards_on
        save_config(self.cfg)
        self._render("keep" if rec.action == "vault" else "clean")

    # ── origen / destino
    def _age_days(self):
        return dict(AGE_OPTIONS).get(self.age.get(), 0)

    def _add_source(self, p):
        p = os.path.abspath(p)
        if any(is_inside(p, s) for s in self.sources):
            return
        self.sources = [s for s in self.sources if not is_inside(s, p)]  # si agrego el padre, saco los hijos
        self.sources.append(p)
        self._refresh_list()

    def _refresh_list(self):
        if self.step["keep"] == 1:
            self._render("keep")

    def _remove_source(self, s):
        self.sources = [x for x in self.sources if x != s]
        self._refresh_list()

    def _add_dir(self):
        d = filedialog.askdirectory(title="Carpeta a guardar en el HDD")
        if d:
            self._add_source(d)

    def _add_files(self):
        for f in filedialog.askopenfilenames(title="Archivos a guardar en el HDD"):
            self._add_source(f)

    def _on_drop(self, event):
        for p in self.root.tk.splitlist(event.data):
            self._add_source(p)

    def _pick_dest(self, then=None):
        d = filedialog.askdirectory(title="Elegí el HDD externo (o una carpeta adentro)")
        if d:
            self.dest.set(os.path.abspath(d))
            self.cfg["dest"] = self.dest.get()
            save_config(self.cfg)
        self._draw_head()
        if then is not None and self.dest.get() and os.path.isdir(self.dest.get()):
            self._go("keep", then)
        elif not self._is_busy:
            self._render("keep")

    def _pick_an_root(self):
        if self._is_busy:
            return
        d = filedialog.askdirectory(title="¿Qué analizo? (tu usuario o un disco)", initialdir=self.an_root.get())
        if d:
            self._set_an_root(d)

    def _on_root_drop(self, event):
        paths = [p for p in self.root.tk.splitlist(event.data) if os.path.isdir(p)]
        if paths and not self._is_busy:
            self._set_an_root(paths[0])

    def _set_an_root(self, d):
        self.an_root.set(os.path.abspath(d))
        self.cfg["an_root"] = self.an_root.get()
        save_config(self.cfg)
        if self.report and _norm(self.report.root) != _norm(self.an_root.get()):
            self.report = None  # el análisis era de otra carpeta
            self._render_report()
        self._refresh_disk()
        self._render("clean")

    def _open_logs(self):
        d = Path(self.dest.get() or ".")
        p = next((x for x in (d / LOG_DIR, d / LEGACY_LOG_DIR) if x.is_dir()), None)
        if p:
            open_folder(str(p))
        else:
            messagebox.showinfo(APP_NAME, "Todavía no hay logs en ese destino.")

    # ── estado
    def _busy(self, on):
        self._is_busy = on
        if on:
            self.prog, self.flash, self.an_error = None, "", ""
            self.prog_num.set({"analyze": "0 archivos", "vault": "0 %"}.get(self.busy_kind, "…"))
        for b in (self.b_send, self.b_del):
            self._set_btn(b, not on)
        self._rerender()

    def _start(self, kind, target, *args):
        self.cancel.clear()
        self.busy_kind = kind
        self.worker = threading.Thread(target=target, args=args, daemon=True)
        self._busy(True)
        self.worker.start()

    def _run(self, confirm=True) -> bool:
        """Chequea, (confirma) y arranca el guardado en el HDD. Devuelve True si arrancó."""
        mode = self.mode.get()
        errors, warnings = preflight(self.sources, self.dest.get(), mode)
        if errors:
            messagebox.showerror(APP_NAME, "\n\n".join(errors))
            return False
        if confirm and warnings and not messagebox.askyesno(APP_NAME, "\n\n".join(warnings) + "\n\n¿Sigo igual?"):
            return False
        days = self._age_days()
        self.cfg.update(dest=self.dest.get(), mode=mode, age=self.age.get(), full_path=self.full_path.get())
        save_config(self.cfg)
        self.bar.configure(mode="determinate")
        self.bar["value"] = 0
        self.stats_txt.set("arrancando…")
        self._write("ok", f"── arranca: {'MOVER' if mode == MODE_MOVE else 'COPIA'} → {self.dest.get()}"
                          + (f" · filtro +{days} días" if days else ""))
        emit = lambda *a: self.q.put(a)  # noqa: E731
        self.step["keep"] = 3
        self._start("vault", run_job, list(self.sources), self.dest.get(), mode, self.cancel, emit, days,
                    self.full_path.get())
        return True

    def _cancel(self):
        self.cancel.set()
        self.status.set("cancelando… (termino el archivo actual de forma segura)")

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_NAME, "Hay una operación en curso. ¿Cancelar y salir?"):
                return
            self.cancel.set()
            self.worker.join(timeout=5)
        self.root.destroy()

    # ── análisis
    def _analyze(self):
        if self._is_busy:
            return
        root = self.an_root.get()
        if not os.path.isdir(root):
            return messagebox.showerror(APP_NAME, f"No encuentro esta carpeta:\n{root}\n\n"
                                                  "Conectá el disco donde está o elegí otra.")
        self.cfg["an_root"] = root
        save_config(self.cfg)
        self.bar.configure(mode="indeterminate")
        self.bar.start(12)
        self._write("ok", f"── análisis de {root}")
        self.nb.select(self.tab_clean)
        self._refresh_disk()
        self.status.set("arrancando el análisis…")
        self.step["clean"] = 0

        def work():
            try:
                rep = analyze(root, self.cancel, lambda m: self.q.put(("current", m)))
                self.q.put(("an_done", rep))
            except Cancelled:
                self.q.put(("an_done", None))
            except Exception as e:  # noqa: BLE001
                self.q.put(("log", "err", f"Error en el análisis: {e}"))
                self.q.put(("an_done", None))

        self._start("analyze", work)

    def _render_report(self, keep_zoom=False):
        rep = self.report
        for t in self.trees.values():
            t.delete(*t.get_children())
        self.iid_paths.clear()
        self.iid_hint.clear()
        self.path_info.clear()
        self.map.set_tree(rep.tree if rep else None, keep_zoom)
        self._show_ex()
        if not rep:
            self.ex_summary.configure(text="")
            return
        for rec in rep.recs:
            pid = f"r:{rec.key}"
            self.t_rec.insert("", "end", iid=pid, text=f"{BADGE[rec.safety]} {rec.title}",
                              values=(human(rec.size), len(rec.items)), tags=(rec.safety,))
            self.iid_paths[pid] = [i.path for i in rec.items]
            self.iid_hint[pid] = rec.why
            groups, gsize = {}, defaultdict(int)
            for j, it in enumerate(rec.items):
                self.path_info[it.path] = (it.size, rec.safety)
                if j >= MAX_ROWS:
                    continue
                iid = f"r:{rec.key}:{j}"
                parent = pid
                label = f"{BIN_NAME} ({it.note})" if it.path == BIN_PATH else it.path
                if rec.key == "dups" and it.ref:  # duplicados: agrupados bajo el original que se conserva
                    gid = groups.get(it.ref)
                    if gid is None:
                        gid = groups[it.ref] = f"r:dups:g{len(groups)}"
                        self.t_rec.insert(pid, "end", iid=gid, open=True, tags=("muted",), values=("", ""),
                                          text=f"✔ se conserva: {it.ref}")
                        self.iid_paths[gid] = []  # elegir el grupo = elegir sus copias, nunca el original
                        self.iid_hint[gid] = f"original que se conserva (no se toca): {it.ref}"
                    self.iid_paths[gid].append(it.path)
                    gsize[gid] += it.size
                    parent = gid
                    label = f"{it.path}   ·   {'MISMA carpeta' if same_folder(it.path, it.ref) else 'OTRA carpeta'}"
                self.t_rec.insert(parent, "end", iid=iid, text=label, values=(human(it.size), ""), tags=("item",))
                self.iid_paths[iid] = [it.path]
                self.iid_hint[iid] = it.note
            for gid, s in gsize.items():
                self.t_rec.item(gid, values=(human(s), len(self.iid_paths[gid])))
            if len(rec.items) > MAX_ROWS:
                self.t_rec.insert(pid, "end", iid=f"r:{rec.key}:more", tags=("muted",), values=("", ""),
                                  text=f"… y {len(rec.items) - MAX_ROWS} más (seleccioná la categoría para incluirlos)")
        for i, (size, mt, path, sysf) in enumerate(rep.top_files):
            iid = f"f:{i}"
            self.t_files.insert("", "end", iid=iid, values=(human(size), age_txt(mt), path),
                                tags=("muted",) if sysf else ("item",))
            self.iid_paths[iid] = [path]
            self.iid_hint[iid] = ("archivo de programa/sistema: borralo solo si sabés qué es" if sysf
                                  else f"modificado por última vez hace {age_txt(mt)}")
            self.path_info.setdefault(path, (size, "sistema" if sysf else "manual"))
        tot = rep.total or 1
        for i, (p, s, kids) in enumerate(rep.top_dirs):
            iid = f"d:{i}"
            self.t_dirs.insert("", "end", iid=iid, text=os.path.basename(p) or p,
                               values=(human(s), f"{s * 100 / tot:.1f}"), tags=("item",))
            self.iid_paths[iid] = [p]
            self.iid_hint[iid] = p
            self.path_info.setdefault(p, (s, "manual"))
            for j, (q, t) in enumerate(kids):
                cid = f"d:{i}:{j}"
                self.t_dirs.insert(iid, "end", iid=cid, text=os.path.basename(q),
                                   values=(human(t), f"{t * 100 / tot:.1f}"), tags=("muted",))
                self.iid_paths[cid] = [q]
                self.iid_hint[cid] = q
                self.path_info.setdefault(q, (t, "manual"))
        self.ex_summary.configure(text=f"{human(rep.total)} en {rep.n_files:,} archivos".replace(",", ".")
                                  + (f" · {rep.cloud} solo en la nube, ignorados" if rep.cloud else ""))

    def _summary(self):
        rep = self.report
        return (f"{human(rep.total)} en {rep.n_files:,} archivos · ".replace(",", ".")
                + f"seguro: {human(rep.by_safety('seguro'))} · a revisar: {human(rep.by_safety('revisar'))} · "
                  f"para el HDD: {human(rep.by_safety('vault'))}")

    def _on_select(self, event):
        t = event.widget
        sel = t.selection()
        if not sel:
            return
        tot = sum(self.path_info.get(p, (0,))[0] for p in self._selected_paths(t))
        hint = self.iid_hint.get(t.focus() or sel[0], "")
        self.an_hint.set(f"selección: {human(tot)}  ·  {hint}")

    def _selected_paths(self, tree):
        seen, out = set(), []
        for iid in tree.selection():
            for p in self.iid_paths.get(iid, []):
                if p not in seen:
                    seen.add(p)
                    out.append(p)
        dirs = sorted((p for p in out if p != BIN_PATH and os.path.isdir(p)), key=len)
        if dirs:  # si elegiste una carpeta y algo de adentro, queda solo la carpeta
            out = [p for p in out if p == BIN_PATH or not any(d != p and is_inside(p, d) for d in dirs)]
        return out

    def _map_paths(self):
        n = self.map.sel
        return [n.path] if n is not None and n.path else []

    def _send_paths(self, paths):
        paths = [p for p in paths if p != BIN_PATH and os.path.exists(p)]
        if not paths:
            return messagebox.showinfo(APP_NAME, "Seleccioná qué guardar en el HDD.")
        for p in paths:
            self._add_source(p)
        self.full_path.set(True)
        if self._age_days():  # con filtro, un proyecto podría quedar mitad acá y mitad en el HDD
            self.age.set(AGE_OPTIONS[0][0])
        self._write("ok", f"{len(paths)} elemento(s) sumados a BACKUP.")
        self.nb.select(self.tab_keep)
        self._go("keep", 1 if self.dest.get() and os.path.isdir(self.dest.get()) else 0)

    def _delete_warnings(self, paths):
        kinds = {self.path_info.get(p, (0, "manual"))[1] for p in paths if p != BIN_PATH}
        out = []
        if BIN_PATH in paths:
            out.append(f"Incluye vaciar la {BIN_NAME.lower()}.")
        if "vault" in kinds:
            out.append("⚠ Hay cosas recomendadas para GUARDAR en el HDD, no para borrar. Si las borrás, no vuelven.")
        if "revisar" in kinds:
            out.append("⚠ Hay cosas marcadas para REVISAR. Asegurate de que no sean lo único que tenés.")
        if "sistema" in kinds or any(f"{os.sep}AppData{os.sep}" in p for p in paths
                                     if self.path_info.get(p, (0, ""))[1] not in ("seguro", "revisar")
                                     and p != BIN_PATH):
            out.append("⚠ Hay archivos de programas (AppData/sistema): borrarlos puede romper apps.")
        return out

    def _delete_flow(self, paths, confirm=True, origin=None):
        """Borra en segundo plano. Desde EXPLORAR pide confirmación; desde LIMPIAR el paso ya la pidió."""
        if not paths:
            return messagebox.showinfo(APP_NAME, "Seleccioná qué borrar.")
        has_bin = BIN_PATH in paths
        warn = self._delete_warnings(paths)
        paths = [p for p in paths if p != BIN_PATH]
        protected = [p for p in paths if is_protected(p)]
        if protected:
            return messagebox.showerror(APP_NAME, "Esto no lo borro nunca (sistema, raíz o carpeta de usuario):\n\n"
                                        + "\n".join(protected[:8]))
        bin_size = self.path_info.get(BIN_PATH, (0,))[0] if has_bin else 0
        size = sum(self.path_info.get(p, (0,))[0] for p in paths) + bin_size
        n = len(paths) + (1 if has_bin else 0)
        if confirm:
            lines = ["  " + (p if len(p) < 80 else "…" + p[-78:]) for p in paths[:6]]
            more = f"\n  … y {len(paths) - 6} más" if len(paths) > 6 else ""
            if not messagebox.askyesno(
                    APP_NAME,
                    f"Vas a BORRAR PARA SIEMPRE {n} elemento(s), ~{human(size)}.\n"
                    f"No pasa por la papelera (así se libera el espacio de verdad).\n\n"
                    + "".join(w + "\n" for w in warn) + "\n" + "\n".join(lines) + f"{more}\n\n¿Dale?",
                    icon="warning"):
                return
        self.bar.configure(mode="indeterminate")
        self.bar.start(12)
        self._write("warn", f"── borrando {n} elemento(s)…")
        if origin == "clean":
            self.step["clean"] = 3

        def work():
            if paths:
                res = delete_paths(paths, self.cancel, lambda *a: self.q.put(a))
            else:
                res = dict(freed=0, deleted=[], errors=0, log_path="")
            if has_bin and not self.cancel.is_set():
                if empty_recycle_bin():
                    res["bin"] = True
                    res["freed"] += bin_size
                else:
                    res["errors"] += 1
                    self.q.put(("log", "err", "no pude vaciar la papelera"))
            self.q.put(("del_done", res))

        self._start("delete", work)

    def _open_paths(self, paths):
        paths = [p for p in paths if p != BIN_PATH]
        if paths and os.path.exists(paths[0]):
            reveal(paths[0])

    # ── cola de eventos del worker
    def _poll(self):
        try:
            while True:
                kind, *args = self.q.get_nowait()
                getattr(self, f"_on_{kind}")(*args)
        except queue.Empty:
            pass
        self.root.after(80, self._poll)

    def _write(self, level, msg):
        self.log.configure(state="normal")
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  ", "time")
        self.log.insert("end", f"{msg}\n", level)
        if int(self.log.index("end-1c").split(".")[0]) > 5000:
            self.log.delete("1.0", "1000.0")
        self.log.see("end")
        self.log.configure(state="disabled")
        short = msg if len(msg) < 140 else msg[:137] + "…"
        self.last_msg.set(f"› {short}")
        self.last_lbl.configure(fg={"info": MUTED, "ok": MUTED, "warn": AMBER, "err": RED}.get(level, MUTED))

    def _on_log(self, level, msg):
        self._write(level, msg)

    def _on_current(self, text):
        if self.busy_kind == "analyze":
            m = re.search(r"([\d.]+ archivos)", text)
            if m:
                self.prog_num.set(m.group(1))
        elif self.busy_kind == "delete":
            m = re.search(r"\[(\d+)/(\d+)\]", text)
            if m:
                self.prog = int(m.group(1)), int(m.group(2))
                self.prog_num.set(f"{self.prog[0]} de {self.prog[1]}")
        self.status.set(text)

    def _stop_bar(self, full=True):
        self.bar.stop()
        self.bar.configure(mode="determinate")
        self.bar["value"] = 1000 if full else 0

    def _on_progress(self, st, elapsed):
        total = st["total_bytes"] or 1
        self.bar["value"] = min(1000, st["done_bytes"] * 1000 / total)
        self.prog_num.set(f"{min(100, int(st['done_bytes'] * 100 / total))} %")
        speed = st["done_bytes"] / elapsed if elapsed > 0 else 0
        eta = (st["total_bytes"] - st["done_bytes"]) / speed if speed > 0 else 0
        self.stats_txt.set(f"{human(st['done_bytes'])} / {human(st['total_bytes'])} · {human(speed)}/s · "
                           f"faltan ~{int(eta // 60)}m{int(eta % 60):02d}s")

    def _forget_gone(self, gone=()):
        """Saca del análisis lo que ya no existe (borrado o movido al HDD)."""
        rep = self.report
        if not rep:
            return
        exists = lambda p: p == BIN_PATH or os.path.lexists(p)  # noqa: E731
        lost = {_norm(i.path) for r in rep.recs for i in r.items if not exists(i.path)} | {_norm(p) for p in gone}
        for r in rep.recs:
            r.items = [i for i in r.items if exists(i.path)]
        rep.recs = [r for r in rep.recs if r.items]
        rep.top_files = [f for f in rep.top_files if exists(f[2])]
        rep.top_dirs = [(p, s, [k for k in kids if exists(k[0])]) for p, s, kids in rep.top_dirs if exists(p)]
        rep.total = max(0, rep.total - prune_tree(rep.tree, lost))
        self._render_report(keep_zoom=True)

    def _after_change(self, freed):
        if freed > 0:
            self._set_total(add_freed(freed))
        self._refresh_disk()

    def _finish(self):
        self.busy_kind = None
        self.worker = None
        self._busy(False)

    def _on_done(self, st):
        if st.get("aborted"):
            self.flash = "error"
            self.status.set("no entra en el destino: no copié nada")
        else:
            if not st["cancelled"]:
                self.bar["value"] = 1000
            lvl = "err" if st["errors"] else ("warn" if st["cancelled"] or st["skipped"] else "ok")
            self.flash = "listo" if lvl == "ok" else "aviso"
            self._write(lvl, f"✔ fin · copiados {st['copied']} · ya estaban {st['already']} · borrados {st['deleted']} · "
                             f"LIBERADO {human(st['freed'])} · salteados {st['skipped']} · errores {st['errors']}")
            if st.get("log_path"):
                self._write("info", f"log: {st['log_path']}")
            self.status.set("listo." if not st["cancelled"] else "cancelado.")
            self._bell()
        if self._saved_sources is not None:  # lo elegido a mano que no se movió queda en la lista
            gone = set(self.sources) - set(self._saved_sources)
            self.sources = [s for s in self._saved_sources if os.path.exists(s) and s not in gone]
            self._saved_sources = None
        self.result["keep"] = st
        self.step["keep"] = 3
        if st.get("freed"):
            self._forget_gone()
            self._after_change(st["freed"])
        self._finish()

    def _on_an_done(self, rep):
        self._stop_bar(rep is not None)
        if rep is None:
            if self.cancel.is_set():
                self.status.set("análisis cancelado.")
            else:
                self.flash = "error"
                self.an_error = ("No pude terminar el análisis. Fijate que el disco siga conectado y que tengas "
                                 "permiso sobre esa carpeta, o elegí otra.")
                self.status.set("el análisis se cortó.")
            self._finish()
            return
        self.report = rep
        self._render_report()
        self._refresh_disk()
        self.status.set(f"análisis listo en {rep.elapsed:.1f}s · {rep.n_dirs:,} carpetas".replace(",", "."))
        self._write("ok", "✔ " + self._summary())
        if rep.dups_partial:
            self._write("warn", f"duplicados: frené a los {DUP_SECS // 60} minutos y muestro lo encontrado hasta ahí. "
                                "Para buscar el resto, analizá una carpeta más chica.")
        if rep.skipped_mounts:
            self._write("info", f"otros discos montados adentro, no analizados: {', '.join(rep.skipped_mounts[:5])}. "
                                "Si querés revisarlos, elegilos aparte.")
        if rep.errors:
            self._write("info", f"{rep.errors} carpetas/archivos sin permiso de lectura (normal en carpetas de sistema).")
        self.step["clean"] = 1
        self.flash = "listo"
        self._bell()
        self._finish()

    def _on_del_done(self, res):
        self._stop_bar()
        gone = set(res["deleted"])
        lvl = "warn" if res["errors"] else "ok"
        self.flash = "aviso" if res["errors"] else "listo"
        self._gesture = True
        self._write(lvl, f"✔ borrado · {len(gone)} elemento(s) · LIBERADO {human(res['freed'])}"
                         + (" · papelera vaciada" if res.get("bin") else "")
                         + (f" · {res['errors']} con problemas" if res["errors"] else ""))
        if res.get("log_path"):
            self._write("info", f"log: {res['log_path']}")
        self.status.set("listo.")
        self.result["clean"] = res
        if self.report and res.get("bin"):
            self.report.recs = [r for r in self.report.recs if r.key != "bin"]
        self._forget_gone(gone)
        self._after_change(res["freed"])
        self._finish()


def main():
    sys.setrecursionlimit(10000)
    migrated = migrate_legacy()
    if "--preset" in sys.argv[1:]:  # modo programado: sin ventana
        sys.exit(auto_main(sys.argv[1:]))
    if tk is None:
        print("Falta tkinter. Viene con el instalador oficial de python.org (en Mac con Homebrew: brew install python-tk).")
        sys.exit(1)
    try:  # nitidez en pantallas HiDPI de Windows (antes de crear la ventana)
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    try:  # que la barra de tareas muestre nuestro icono y no el de Python
        from ctypes import windll
        windll.shell32.SetCurrentProcessExplicitAppUserModelID("Teskadev.LimpiaGuarda")
    except Exception:  # noqa: BLE001
        pass
    load_fonts()    # antes de crear la ventana: en Mac, Tk lee las familias al arrancar
    dnd_files = None
    try:
        from tkinterdnd2 import TkinterDnD, DND_FILES
        root = TkinterDnD.Tk()
        dnd_files = DND_FILES
    except Exception:  # noqa: BLE001
        root = tk.Tk()
    if IS_MAC:  # macOS dibuja las fuentes a 72 ppp: se agrandan para que se vean como en Windows
        root.tk.call("tk", "scaling", 1.333)
    app = App(root, dnd_files)
    for m in migrated:
        app._write("info", f"de Teska Vault a {APP_NAME}: {m}")
    root.mainloop()


if __name__ == "__main__":
    main()

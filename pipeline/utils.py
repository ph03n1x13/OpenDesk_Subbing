"""
pipeline/utils.py — Shared Cross-Platform Paths, Blobs, Logging & File Locking
==============================================================================
1. Every path uses `pathlib.Path` (cross-platform Linux/macOS/Windows).
2. All file reads/writes specify `encoding="utf-8"`.
3. Terminal stdout prints strictly ASCII-safe strings so Windows cp1252 never crashes.
4. Advisory single-instance locking uses `filelock.FileLock`.
5. Raw attachments are stored once in content-addressed `blobs/<sha[:2]>/<sha><ext>`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import hashlib
import logging
from logging.handlers import RotatingFileHandler
import mimetypes
import os
from pathlib import Path
import re
from typing import Iterator

from filelock import FileLock, Timeout

# ---------------------------------------------------------------------------
# 1. PROJECT & WORKSPACE PATHS
# ---------------------------------------------------------------------------
PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
WEB_DIR = PROJECT_ROOT / "web"

STYLE_GUIDE_DEFAULT_FILE = PROJECT_ROOT / "style_guide.md"

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


@dataclass(frozen=True)
class WorkspacePaths:
    """Resolved runtime directory layout for a given workspace root."""

    root: Path

    @property
    def env_file(self) -> Path:
        return self.root / ".env"

    @property
    def config_file(self) -> Path:
        return self.root / "config.json"

    @property
    def state_style_guide_file(self) -> Path:
        return self.state_dir / "style_guide.md"

    @property
    def style_guide_file(self) -> Path:
        override = self.state_style_guide_file
        if override.is_file():
            return override
        local = self.root / "style_guide.md"
        if local.is_file() or self.root == PROJECT_ROOT:
            return local
        return STYLE_GUIDE_DEFAULT_FILE

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def db_file(self) -> Path:
        return self.state_dir / "desk.db"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "desk.lock"

    @property
    def blobs_dir(self) -> Path:
        return self.root / "blobs"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "pipeline.log"


_ACTIVE_PATHS = WorkspacePaths(PROJECT_ROOT)


def get_paths() -> WorkspacePaths:
    """Return the active `WorkspacePaths` instance (repo root by default)."""
    return _ACTIVE_PATHS


def reset_logger() -> None:
    """Close and detach active file handlers so log targets switch cleanly in tests."""
    global _LOGGER
    logger = logging.getLogger("opendesk_subbing")
    for handler in list(logger.handlers):
        try:
            handler.close()
        except Exception:
            pass
        logger.removeHandler(handler)
    _LOGGER = None


@contextmanager
def use_workspace_root(root: Path) -> Iterator[WorkspacePaths]:
    """Temporarily route all state, blobs, config, and logs to `root`."""
    global _ACTIVE_PATHS
    prev_paths = _ACTIVE_PATHS
    reset_logger()
    _ACTIVE_PATHS = WorkspacePaths(root.resolve())
    try:
        yield _ACTIVE_PATHS
    finally:
        reset_logger()
        _ACTIVE_PATHS = prev_paths


def ensure_runtime_dirs() -> None:
    """Create runtime state, blobs, and logs directories if missing."""
    paths = get_paths()
    for folder in (paths.state_dir, paths.blobs_dir, paths.logs_dir):
        folder.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 2. FILE PERMISSIONS & ATOMIC I/O
# ---------------------------------------------------------------------------
def harden_private_file_permissions(*paths: Path) -> None:
    """Restrict sensitive files (`.env`, `config.json`) to owner read/write (`0600`) on POSIX."""
    if os.name == "nt":
        return
    for p in paths:
        try:
            if p.is_file():
                os.chmod(p, 0o600)
        except OSError:
            pass


def is_file_group_or_world_accessible(path: Path) -> bool:
    """Return True on POSIX if `path` has group or world read/write/exec permission bits."""
    if os.name == "nt" or not path.is_file():
        return False
    try:
        return bool(path.stat().st_mode & 0o077)
    except OSError:
        return False


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write bytes via a sibling `.tmp` file + `os.replace`."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def atomic_write_text(target: Path, content: str) -> None:
    """Atomically write UTF-8 text via a sibling `.tmp` file."""
    atomic_write_bytes(target, content.encode("utf-8"))


# ---------------------------------------------------------------------------
# 3. CONTENT-ADDRESSED BLOB STORE (`blobs/<sha[:2]>/<sha><ext>`)
# ---------------------------------------------------------------------------
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def save_blob(data: bytes, ext: str = "") -> tuple[str, Path]:
    """Store immutable bytes once under `blobs/<sha[:2]>/<sha><ext>` and return `(sha256, path)`."""
    digest = sha256_bytes(data)
    clean_ext = ext.lower().strip()
    if not SAFE_EXT_RE.match(clean_ext):
        clean_ext = ""
    bucket = get_paths().blobs_dir / digest[:2]
    target = bucket / f"{digest}{clean_ext}"
    if not target.is_file():
        # Reuse existing blob with same digest even if extension differed
        existing = find_blob_path(digest)
        if existing is not None:
            return digest, existing
        atomic_write_bytes(target, data)
    return digest, target


def find_blob_path(sha256: str) -> Path | None:
    """Safely locate a stored blob by 64-char hex SHA-256 (immune to path traversal)."""
    digest = (sha256 or "").strip().lower()
    if not SHA256_HEX_RE.match(digest):
        return None
    bucket = get_paths().blobs_dir / digest[:2]
    if not bucket.is_dir():
        return None
    for candidate in bucket.iterdir():
        if candidate.is_file() and candidate.name.startswith(digest):
            return candidate
    return None


# ---------------------------------------------------------------------------
# 4. ASCII-SAFE CONSOLE & ROTATING FILE LOGGING
# ---------------------------------------------------------------------------
def ascii_safe(text: str) -> str:
    """Strip/replace non-ASCII characters so Windows PowerShell/CMD never crashes."""
    return text.encode("ascii", errors="replace").decode("ascii")


def console(message: str) -> None:
    """Print an ASCII-safe message to stdout with immediate flush."""
    print(ascii_safe(message), flush=True)


_LOGGER: logging.Logger | None = None


def get_logger() -> logging.Logger:
    """Return a rotating UTF-8 logger writing to `logs/pipeline.log`."""
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER

    paths = get_paths()
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("opendesk_subbing")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        handler = RotatingFileHandler(
            paths.log_file,
            maxBytes=2 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-5s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    _LOGGER = logger
    return logger


def log_event(stage: str, message: str, *, also_print: bool = False) -> None:
    """Write a structured line to `logs/pipeline.log` and optionally print ASCII-safe stdout."""
    get_logger().info("[%s] %s", stage, message)
    if also_print:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        console(f"[{ts}] {stage}: {message}")


# ---------------------------------------------------------------------------
# 5. FILENAME, SLUG & TIMESTAMP HELPERS
# ---------------------------------------------------------------------------
INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MULTI_SPACE_RE = re.compile(r"[\s\-_]+")
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}


def safe_filename(name: str, fallback: str = "attachment") -> str:
    """Sanitize an untrusted filename for Windows, macOS, and Linux."""
    cleaned = INVALID_FS_CHARS.sub("_", name or "").strip(" .")
    cleaned = re.sub(r"\s+", "_", cleaned)
    if not cleaned:
        return fallback
    stem_check = cleaned.split(".", 1)[0].upper()
    if stem_check in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > 120:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 10:
            cleaned = f"{stem[:105]}.{ext}"
        else:
            cleaned = cleaned[:120]
    return cleaned


def safe_slug(text: str, max_len: int = 60, fallback: str = "Press_Release") -> str:
    """Build a clean ASCII slug suitable for download filenames."""
    raw = text or ""
    ascii_only = raw.encode("ascii", errors="ignore").decode("ascii")
    ascii_only = INVALID_FS_CHARS.sub(" ", ascii_only)
    ascii_only = re.sub(r"[^A-Za-z0-9\s\-]", "", ascii_only)
    slug = MULTI_SPACE_RE.sub("_", ascii_only).strip("_")
    if not slug:
        return fallback
    if len(slug) > max_len:
        cut = slug[:max_len]
        if "_" in cut:
            cut = cut.rsplit("_", 1)[0]
        slug = cut.strip("_") or slug[:max_len]
    return slug


def guess_mime(filename: str, fallback: str = "application/octet-stream") -> str:
    """Guess MIME type from a filename with a safe default fallback."""
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or fallback


def detect_language(text: str) -> str:
    """Classify extracted text as English ('en') or UTF-8 Bengali ('bn')."""
    latin_chars = sum(1 for ch in text if ("A" <= ch <= "Z") or ("a" <= ch <= "z"))
    bangla_chars = sum(1 for ch in text if "\u0980" <= ch <= "\u09FF")
    total_alpha = latin_chars + bangla_chars
    if total_alpha == 0:
        return "en"
    return "en" if (latin_chars / total_alpha) >= 0.55 else "bn"


def now_iso() -> str:
    return datetime.datetime.now().replace(microsecond=0).isoformat()


def today_str() -> str:
    return datetime.date.today().isoformat()


# ---------------------------------------------------------------------------
# 6. ADVISORY PROCESS LOCK (`filelock`)
# ---------------------------------------------------------------------------
class ProcessLock:
    """Non-blocking cross-platform OS advisory lock backed by `filelock`."""

    def __init__(self, lock_file: Path | None = None) -> None:
        self.lock_file = lock_file if lock_file is not None else get_paths().lock_file
        self._lock = FileLock(str(self.lock_file), timeout=0)
        self.acquired = False

    def acquire(self) -> bool:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._lock.acquire(timeout=0)
            self.acquired = True
            return True
        except Timeout:
            self.acquired = False
            return False

    def release(self) -> None:
        if self.acquired:
            try:
                self._lock.release()
            except Exception:
                pass
            self.acquired = False

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()

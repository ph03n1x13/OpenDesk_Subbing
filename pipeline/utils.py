"""
pipeline/utils.py — Shared Cross-Platform Paths, Logging, Slugs & Process Locking
=================================================================================
All modules import path constants and file helpers from here so Linux, macOS, and
Windows behave identically:
1. Every file path uses `pathlib.Path` (never hardcoded `/` or `\\`).
2. All file reads/writes explicitly specify `encoding="utf-8"`.
3. Terminal stdout prints strictly ASCII-safe strings so Windows PowerShell/CMD
   (`cp1252`) never crashes on Bengali or typographic Unicode characters.
"""

from __future__ import annotations

from contextlib import contextmanager
import csv
from dataclasses import dataclass
import datetime
import hashlib
import io
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# ---------------------------------------------------------------------------
# 1. PROJECT DIRECTORY CONSTANTS
# ---------------------------------------------------------------------------
PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent

ENV_FILE = PROJECT_ROOT / ".env"
ENV_EXAMPLE_FILE = PROJECT_ROOT / ".env.example"
CONFIG_FILE = PROJECT_ROOT / "config.json"
CONFIG_EXAMPLE_FILE = PROJECT_ROOT / "config.example.json"
STYLE_GUIDE_FILE = PROJECT_ROOT / "style_guide.md"
REQUIREMENTS_FILE = PROJECT_ROOT / "requirements.txt"

STATE_DIR = PROJECT_ROOT / "state"
STAGING_BATCH_DIR = STATE_DIR / ".staging"
LEDGER_DB_FILE = STATE_DIR / "archive_ledger.db"
LOCK_FILE = STATE_DIR / "pipeline.lock"

LOGS_DIR = PROJECT_ROOT / "logs"
LOG_FILE = LOGS_DIR / "pipeline.log"

WORKSPACE_DIR = PROJECT_ROOT / "workspace"
STAGING_MAIL_DIR = WORKSPACE_DIR / ".staging_mail"
UNEDITED_DIR = WORKSPACE_DIR / "unedited"
READY_FOR_CMS_DIR = WORKSPACE_DIR / "ready_for_cms"
NEEDS_CHECK_DIR = WORKSPACE_DIR / "needs_check"
UPLOADED_TO_CMS_DIR = WORKSPACE_DIR / "uploaded_to_cms"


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
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def staging_batch_dir(self) -> Path:
        return self.state_dir / ".staging"

    @property
    def batch_in_file(self) -> Path:
        return self.staging_batch_dir / "batch_in.txt"

    @property
    def batch_manifest_file(self) -> Path:
        return self.staging_batch_dir / "batch_manifest.json"

    @property
    def batch_out_file(self) -> Path:
        return self.staging_batch_dir / "batch_out.txt"

    @property
    def manual_claim_file(self) -> Path:
        return self.staging_batch_dir / "manual_claim.json"

    @property
    def flush_state_file(self) -> Path:
        return self.state_dir / "last_daily_flush.json"

    @property
    def abort_backoff_file(self) -> Path:
        return self.state_dir / "llm_backoff.json"

    @property
    def ledger_db_file(self) -> Path:
        return self.state_dir / "archive_ledger.db"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "pipeline.lock"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "pipeline.log"

    @property
    def workspace_dir(self) -> Path:
        return self.root / "workspace"

    @property
    def staging_mail_dir(self) -> Path:
        return self.workspace_dir / ".staging_mail"

    @property
    def unedited_dir(self) -> Path:
        return self.workspace_dir / "unedited"

    @property
    def ready_for_cms_dir(self) -> Path:
        return self.workspace_dir / "ready_for_cms"

    @property
    def needs_check_dir(self) -> Path:
        return self.workspace_dir / "needs_check"

    @property
    def uploaded_to_cms_dir(self) -> Path:
        return self.workspace_dir / "uploaded_to_cms"


_ACTIVE_PATHS = WorkspacePaths(PROJECT_ROOT)


def get_paths() -> WorkspacePaths:
    """Return the active `WorkspacePaths` instance (repo root by default)."""
    return _ACTIVE_PATHS


def reset_logger() -> None:
    """Close and detach active file handlers so log targets can switch cleanly in tests."""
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
    """Temporarily route all pipeline state, workspace, config, and logs to `root`."""
    global _ACTIVE_PATHS
    prev_paths = _ACTIVE_PATHS
    reset_logger()
    _ACTIVE_PATHS = WorkspacePaths(root.resolve())
    try:
        yield _ACTIVE_PATHS
    finally:
        reset_logger()
        _ACTIVE_PATHS = prev_paths


def ensure_workspace_Skeleton() -> None:
    """Create all runtime state, log, and workspace directories if missing."""
    paths = get_paths()
    for folder in (
        paths.state_dir,
        paths.staging_batch_dir,
        paths.logs_dir,
        paths.workspace_dir,
        paths.staging_mail_dir,
        paths.unedited_dir,
        paths.ready_for_cms_dir,
        paths.needs_check_dir,
        paths.uploaded_to_cms_dir,
    ):
        folder.mkdir(parents=True, exist_ok=True)
    # Apply owner-only directory permissions (0700) to private runtime state & logs on POSIX
    if os.name != "nt":
        for private_dir in (paths.state_dir, paths.logs_dir):
            try:
                private_dir.chmod(0o700)
            except OSError:
                pass


def harden_private_file_permissions(*paths: Path) -> None:
    """Restrict sensitive files (e.g. `.env`, `config.json`) to owner read/write (`0600`) on POSIX."""
    if os.name == "nt":
        return
    for p in paths:
        if p.is_file():
            try:
                p.chmod(0o600)
            except OSError:
                pass


def is_file_group_or_world_accessible(path: Path) -> bool:
    """Return True on POSIX if `path` exposes any group or world permission bits (`mode & 0o077`)."""
    if os.name == "nt" or not path.is_file():
        return False
    return bool(path.stat().st_mode & 0o077)


# ---------------------------------------------------------------------------
# 2. LOGGING & SAFE CONSOLE OUTPUT
# ---------------------------------------------------------------------------
def ascii_safe(text: str) -> str:
    """Convert non-ASCII characters into safe escapes for Windows cp1252 consoles."""
    return text.encode("ascii", "backslashreplace").decode("ascii")


def console(message: str) -> None:
    """Print an ASCII-safe timestamped status line to stdout."""
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {ascii_safe(message)}", flush=True)


_LOGGER: logging.Logger | None = None


def get_logger() -> logging.Logger:
    """Return a UTF-8 rotating file logger (`logs/pipeline.log`, 5 MB x 5 backups)."""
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
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        formatter = logging.Formatter(
            fmt="[%(asctime)s] %(levelname)-7s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    _LOGGER = logger
    return logger


def log_event(stage: str, message: str, *, also_print: bool = False) -> None:
    """Write a structured UTF-8 audit line to `logs/pipeline.log` (and optionally console)."""
    line = f"{stage:<16} | {message}"
    get_logger().info(line)
    if also_print:
        console(f"{stage}: {message}")


# ---------------------------------------------------------------------------
# 3. CROSS-PLATFORM SLUGS, HASHES & ATOMIC FILE HELPERS
# ---------------------------------------------------------------------------
# Characters forbidden in Windows or POSIX filenames, plus control chars
WINDOWS_RESERVED_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
WINDOWS_DEVICE_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def safe_filename(name: str, fallback: str = "attachment") -> str:
    """
    Sanitize an arbitrary email attachment filename for safe saving on Windows & Linux.
    Preserves UTF-8 Bengali and Latin letters while removing path separators and reserved chars.
    """
    cleaned = WINDOWS_RESERVED_RE.sub("_", name).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return fallback
    stem = Path(cleaned).stem
    suffix = Path(cleaned).suffix
    if stem.upper() in WINDOWS_DEVICE_NAMES:
        stem = f"_{stem}"
    # Keep stem reasonably bounded so deep folder paths never hit Windows 260-char MAX_PATH
    if len(stem) > 80:
        stem = stem[:80].rstrip(" ._")
    return f"{stem}{suffix}"


def safe_slug(text: str, max_len: int = 60, fallback: str = "Press_Release") -> str:
    """
    Turn a headline or email subject into a clean, readable folder/file base name.
    Example:
        "Prime Bank signs Tk5,000 crore MoU with Toyo Auto!"
        -> "Prime_Bank_signs_Tk5000_crore_MoU_with_Toyo_Auto"
    """
    # Strip common forwarding prefixes first (`Fwd:`, `Re:`, `[External]`)
    stripped = re.sub(r"^(?:\s*(?:fwd?|re|fw)\s*:\s*)+", "", text, flags=re.IGNORECASE)
    stripped = WINDOWS_RESERVED_RE.sub(" ", stripped)
    # Keep Unicode letters/marks/numbers (supports both English & UTF-8 Bengali), replace punctuation with spaces
    cleaned = re.sub(r"[^\w\u0980-\u09FF\s-]", "", stripped, flags=re.UNICODE)
    tokens = [tok for tok in re.split(r"[\s_]+", cleaned.strip()) if tok]
    if not tokens:
        return fallback

    slug = "_".join(tokens)
    if len(slug) > max_len:
        # Cut cleanly on word boundary if possible
        cut = slug[:max_len]
        if "_" in cut:
            cut = cut.rsplit("_", 1)[0]
        slug = cut.strip("._-") or slug[:max_len]

    if slug.upper() in WINDOWS_DEVICE_NAMES:
        slug = f"PR_{slug}"
    return slug or fallback


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return hex SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write bytes to a `.part` sibling first, then atomically replace `target`."""
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(f".{target.name}.part")
    part.write_bytes(data)
    part.replace(target)


def atomic_write_text(target: Path, content: str) -> None:
    """Write UTF-8 text atomically via a `.part` file."""
    atomic_write_bytes(target, content.encode("utf-8"))


def unique_dir_path(parent: Path, folder_name: str) -> Path:
    """Return a non-colliding directory path inside `parent`."""
    parent.mkdir(parents=True, exist_ok=True)
    candidate = parent / folder_name
    counter = 2
    while candidate.exists():
        candidate = parent / f"{folder_name}_{counter}"
        counter += 1
    return candidate


def unique_file_path(parent: Path, filename: str) -> Path:
    """Return a non-colliding file path inside `parent`."""
    parent.mkdir(parents=True, exist_ok=True)
    clean_name = safe_filename(filename)
    candidate = parent / clean_name
    stem, suffix = candidate.stem, candidate.suffix
    counter = 2
    while candidate.exists():
        candidate = parent / f"{stem}_{counter}{suffix}"
        counter += 1
    return candidate


def now_iso() -> str:
    """Current local timestamp in ISO-8601 format (seconds precision)."""
    return datetime.datetime.now().isoformat(timespec="seconds")


def today_str() -> str:
    """Current local date as `YYYY-MM-DD`."""
    return datetime.date.today().isoformat()


# ---------------------------------------------------------------------------
# 4. SINGLE-INSTANCE PROCESS LOCK (`state/pipeline.lock`)
# ---------------------------------------------------------------------------
def _is_pid_alive(pid: int) -> bool:
    """Check whether a given OS process ID is still running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        # Prefer Windows kernel32 OpenProcess + STILL_ACTIVE (259); fall back to CSV tasklist.
        try:
            import ctypes

            process_query_limited_info = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
            if handle:
                try:
                    exit_code = ctypes.c_uint(0)
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return exit_code.value == still_active
                    return True
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            pass

        import subprocess

        kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )
        for row in csv.reader(io.StringIO(res.stdout)):
            if len(row) >= 2 and row[1].strip() == str(pid):
                return True
        return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


class ProcessLock:
    """
    Context manager preventing two `--once` cron jobs, `--daemon` instances, or
    `/edit-prs` commands from running concurrently. Uses OS advisory file locking
    (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows) so stale locks left by
    crashed processes are recovered atomically without TOCTOU unlink races.
    """

    def __init__(self, lock_path: Path | None = None, max_stale_seconds: int = 7200) -> None:
        self.lock_path = lock_path if lock_path is not None else get_paths().lock_file
        self.max_stale_seconds = max_stale_seconds
        self.acquired = False
        self._fh: Any = None

    def acquire(self) -> bool:
        if self.acquired:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[name-defined]
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[name-defined]
        except OSError:
            fh.close()
            return False

        try:
            fh.seek(0)
            fh.truncate(0)
            fh.write(f"{os.getpid()} {now_iso()}\n")
            fh.flush()
            self._fh = fh
            self.acquired = True
            return True
        except Exception:
            try:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[name-defined]
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[name-defined]
            except OSError:
                pass
            fh.close()
            raise

    def release(self) -> None:
        if not self.acquired:
            return
        fh = self._fh
        self._fh = None
        self.acquired = False
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        if fh is not None:
            try:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[name-defined]
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[name-defined]
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

#!/usr/bin/env python3
"""
run_pipeline.py — Single Entry Point for OpenDesk_Subbing
====================================================
One clean command-line script for setup, scheduled cron runs, continuous daemon
operation, manual batch flushing, and health/queue inspection.

Quick Commands:
  python3 run_pipeline.py --setup          # 1-step bootstrap (.venv + deps + config templates)
  python3 run_pipeline.py --doctor         # Check dependencies, LibreOffice, .env & config.json
  python3 run_pipeline.py --once           # Single atomic cycle (ideal for cron / Task Scheduler)
  python3 run_pipeline.py --daemon         # Continuous background loop (polls every N seconds)
  python3 run_pipeline.py --flush-now      # Fetch mail + immediately edit ALL waiting PRs
  python3 run_pipeline.py --status         # Show live queue, packaged count & Free-Tier API usage
  python3 run_pipeline.py --install-cron   # Install 3-minute user cron / Task Scheduler job
  python3 run_pipeline.py --uninstall-cron # Remove scheduled job
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

PROJECT_ROOT = Path(__file__).resolve().parent
VENV_DIR = PROJECT_ROOT / ".venv"
CRON_MARKER = "# OPENDESK_SUBBING_AUTO_SCHEDULE"


# ---------------------------------------------------------------------------
# 1. ZERO-FRICTION `.venv` BOOTSTRAP & AUTO-REEXEC
# ---------------------------------------------------------------------------
def _venv_python_path() -> Path:
    """Return platform-specific Python interpreter path inside `.venv`."""
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _has_required_packages() -> bool:
    """Check whether `python-docx` and `pymupdf` are importable in the active interpreter."""
    try:
        import docx  # noqa: F401
        try:
            import pymupdf  # noqa: F401
        except ImportError:
            import fitz  # noqa: F401
        return True
    except ImportError:
        return False


def ensure_venv_for_runtime() -> None:
    """
    Re-execute inside `.venv` automatically whenever `.venv` exists and is not active;
    otherwise require the packages to be importable in the active interpreter.
    """
    vpy = _venv_python_path()
    if vpy.exists() and Path(sys.prefix).resolve() != VENV_DIR.resolve():
        res = subprocess.run([str(vpy), *sys.argv], check=False)
        sys.exit(res.returncode)

    if _has_required_packages():
        return

    print(
        "DEPENDENCY_MISSING: `python-docx` or `pymupdf` is not installed yet.\n"
        "Run 1-step setup first:\n"
        f"  {'python' if os.name == 'nt' else 'python3'} run_pipeline.py --setup"
    )
    sys.exit(2)


def run_first_time_setup() -> int:
    """
    1-step bootstrap using ONLY Python's standard library:
    1. Creates `.venv` if missing and installs `requirements.txt`.
    2. Copies `.env.example` -> `.env` and `config.example.json` -> `config.json`
       (never overwrites existing user files!).
    3. Invokes `--doctor` inside `.venv` to create workspace folders, initialize
       `state/archive_ledger.db`, and verify LibreOffice + configuration.
    """
    print("=== OpenDesk_Subbing: 1-Step Project Setup ===", flush=True)

    vpy = _venv_python_path()
    if not vpy.exists():
        print("[1/4] Creating local virtual environment (.venv)...", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)], check=True)
    else:
        print("[1/4] Local virtual environment (.venv) already exists.", flush=True)

    req_file = PROJECT_ROOT / "requirements.txt"
    print("[2/4] Installing Python dependencies (python-docx, pymupdf)...", flush=True)
    subprocess.run(
        [str(vpy), "-m", "pip", "install", "--upgrade", "pip", "-q"],
        check=False,
    )
    subprocess.run(
        [str(vpy), "-m", "pip", "install", "-r", str(req_file)],
        check=True,
    )

    print("[3/4] Preparing local configuration files (.env & config.json)...", flush=True)
    env_target = PROJECT_ROOT / ".env"
    env_example = PROJECT_ROOT / ".env.example"
    if not env_target.exists() and env_example.exists():
        shutil.copy2(str(env_example), str(env_target))
        print("      Created `.env` from `.env.example` (gitignored).", flush=True)
    else:
        print("      Kept existing `.env` untouched.", flush=True)

    cfg_target = PROJECT_ROOT / "config.json"
    cfg_example = PROJECT_ROOT / "config.example.json"
    if not cfg_target.exists() and cfg_example.exists():
        shutil.copy2(str(cfg_example), str(cfg_target))
        print("      Created `config.json` from `config.example.json` (gitignored).", flush=True)
    else:
        print("      Kept existing `config.json` untouched.", flush=True)

    # Harden file permissions (0600 owner read/write ONLY) on secrets & private sender lists
    if os.name != "nt":
        for priv_file in (env_target, cfg_target):
            if priv_file.is_file():
                try:
                    priv_file.chmod(0o600)
                except OSError:
                    pass

    print("[4/4] Initializing workspace & running environment diagnostics (--doctor)...", flush=True)
    res = subprocess.run([str(vpy), str(Path(__file__).resolve()), "--doctor"], check=False)
    print("\nSetup complete! Next steps:", flush=True)
    print("  1. Fill in IMAP credentials & GEMINI_API_KEY (or OPENROUTER_API_KEY) in `.env`", flush=True)
    print("  2. Put your real whitelisted sender email addresses in `config.json` (`allowed_senders`)", flush=True)
    print("  3. Test one cycle with: python3 run_pipeline.py --once", flush=True)
    return res.returncode


# ---------------------------------------------------------------------------
# 2. OS SCHEDULER INSTALL / UNINSTALL HELPERS (CRON & WINDOWS SCHTASKS)
# ---------------------------------------------------------------------------
def _preferred_windows_python(py_exec: str) -> str:
    """Prefer `pythonw.exe` next to `python.exe` on Windows so scheduled runs stay hidden."""
    pythonw = Path(py_exec).with_name("pythonw.exe")
    return str(pythonw) if pythonw.is_file() else py_exec


def install_os_schedule(interval_minutes: int = 3) -> int:
    """Install a recurring `--once` schedule in user crontab (POSIX) or Task Scheduler (Windows)."""
    vpy = _venv_python_path()
    py_exec = str(vpy) if vpy.exists() else sys.executable
    script_path = str(Path(__file__).resolve())
    interval = max(1, min(59, interval_minutes))
    (PROJECT_ROOT / "logs").mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        task_name = "OpenDesk_Subbing_Pipeline"
        win_exec = _preferred_windows_python(py_exec)
        cmd = [
            "schtasks",
            "/Create",
            "/SC", "MINUTE",
            "/MO", str(interval),
            "/TN", task_name,
            "/TR", f'"{win_exec}" "{script_path}" --once',
            "/F",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            print(f"Installed Windows Scheduled Task '{task_name}' (every {interval} min).")
            return 0
        print(f"Failed installing Scheduled Task: {res.stderr.strip() or res.stdout.strip()}")
        return 1

    # POSIX (`crontab`)
    if shutil.which("crontab") is None:
        print("`crontab` utility not found on this machine. Use `--daemon` or systemd timer instead.")
        return 1

    existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    lines = [
        ln for ln in (existing.stdout.splitlines() if existing.returncode == 0 else [])
        if CRON_MARKER not in ln
    ]
    cron_line = (
        f'*/{interval} * * * * cd "{PROJECT_ROOT}" && "{py_exec}" "{script_path}" --once '
        f'>/dev/null 2>> "{PROJECT_ROOT / "logs" / "cron.log"}" {CRON_MARKER}'
    )
    lines.append(cron_line)
    new_crontab = "\n".join(lines).strip() + "\n"

    proc = subprocess.run(
        ["crontab", "-"], input=new_crontab, capture_output=True, text=True, check=False
    )
    if proc.returncode == 0:
        print(f"Installed crontab schedule (runs `--once` every {interval} minutes):")
        print(f"  {cron_line}")
        return 0
    print(f"Failed updating crontab: {proc.stderr.strip()}")
    return 1


def uninstall_os_schedule() -> int:
    """Remove the OpenDesk_Subbing recurring schedule from crontab or Windows Task Scheduler."""
    if os.name == "nt":
        task_name = "OpenDesk_Subbing_Pipeline"
        res = subprocess.run(
            ["schtasks", "/Delete", "/TN", task_name, "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            print(f"Removed Windows Scheduled Task '{task_name}'.")
            return 0
        print(f"No Scheduled Task '{task_name}' found (or error: {res.stderr.strip()}).")
        return 0

    if shutil.which("crontab") is None:
        print("`crontab` utility not found.")
        return 0

    existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    if existing.returncode != 0:
        print("No active user crontab found.")
        return 0

    kept = [ln for ln in existing.stdout.splitlines() if CRON_MARKER not in ln]
    new_crontab = ("\n".join(kept).strip() + "\n") if kept else ""
    subprocess.run(["crontab", "-"], input=new_crontab, text=True, check=False)
    print("Removed OpenDesk_Subbing schedule from user crontab.")
    return 0


# ---------------------------------------------------------------------------
# 3. RUNTIME DIAGNOSTICS, STATUS & PIPELINE EXECUTION
# ---------------------------------------------------------------------------
def _mask_email(addr: str) -> str:
    """Mask email local-part for screen-share / diagnostic log privacy (e.g. `pr***@domain.com`)."""
    if "@" not in addr:
        return "***"
    local, domain = addr.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def run_doctor() -> int:
    """Verify workspace folders, SQLite ledger, LibreOffice, `.env`, and `config.json`."""
    from pipeline.config_loader import ConfigManager, load_secrets
    from pipeline.converter_extractor import find_libreoffice
    from pipeline.ledger import ArchiveLedger
    from pipeline.utils import (
        ensure_workspace_Skeleton,
        get_paths,
        is_file_group_or_world_accessible,
    )

    ensure_workspace_Skeleton()
    paths = get_paths()
    _ = ArchiveLedger()  # Ensures `state/archive_ledger.db` tables exist
    cfg_mgr = ConfigManager()
    cfg = cfg_mgr.get_config(strict=True)
    secrets = load_secrets()
    soffice = find_libreoffice(cfg["intake_and_conversion"].get("libreoffice_custom_path", ""))

    print("=== OpenDesk_Subbing Environment Diagnostics ===")
    print(f"  Python Interpreter : {sys.executable} ({sys.version.split()[0]})")
    print("  Python Packages    : OK (`python-docx` + `pymupdf` available)")
    print(
        f"  LibreOffice (.doc) : {'OK (' + soffice + ')' if soffice else 'MISSING (install LibreOffice for legacy .doc/.rtf support)'}"
    )

    env_perm_warn = (
        " [WARNING: group/world accessible! Run: chmod 600 .env]"
        if is_file_group_or_world_accessible(paths.env_file)
        else " (permissions OK)"
    )
    print(f"  .env File          : {'Present' + env_perm_warn if paths.env_file.is_file() else 'Missing (run --setup)'}")
    print(
        f"  IMAP Credentials   : {'Configured (' + _mask_email(secrets.email_address) + ')' if secrets.has_valid_imap() else 'NOT SET (still placeholder values in .env)'}"
    )

    llm_providers = []
    if secrets.gemini_api_key:
        llm_providers.append("Gemini")
    if secrets.openrouter_api_key:
        llm_providers.append("OpenRouter")
    print(
        f"  Free-Tier LLM Keys : {', '.join(llm_providers) if llm_providers else 'NOT SET (add GEMINI_API_KEY or OPENROUTER_API_KEY in .env)'}"
    )

    cfg_perm_warn = (
        " [WARNING: group/world accessible! Run: chmod 600 config.json]"
        if is_file_group_or_world_accessible(paths.config_file)
        else ""
    )
    allowed = cfg["filtering"]["allowed_senders"]
    bt = cfg["batch_trigger"]
    print(f"  Config Source      : {cfg_mgr.describe_source()}{cfg_perm_warn}")
    print(
        f"  Whitelisted Senders: {len(allowed)} configured"
        + (" (WARNING: add real sender addresses in config.json!)" if not allowed else "")
    )
    print(
        f"  Batch Trigger      : X = {bt['batch_trigger_count']} PRs OR {bt['max_wait_minutes']:g}m timeout "
        f"(daily flushes: {', '.join(bt['daily_flush_times']) or 'none'})"
    )
    return 0


def print_status() -> int:
    """Display live queue & Free-Tier usage summary."""
    from pipeline.config_loader import ConfigManager
    from pipeline.ledger import ArchiveLedger
    from pipeline.utils import ensure_workspace_Skeleton

    ensure_workspace_Skeleton()
    cfg_mgr = ConfigManager()
    cfg = cfg_mgr.get_config(strict=True)
    summary = ArchiveLedger().get_status_summary()
    bt = cfg["batch_trigger"]

    print(f"=== OpenDesk_Subbing Status ({summary['date']}) ===")
    print(f"  Active Config File      : {cfg_mgr.describe_source()}")
    print(
        f"  Waiting in unedited/    : {summary['waiting_in_unedited']} / {bt['batch_trigger_count']} PR(s) "
        f"({summary['waiting_words']} words)"
    )
    print(
        f"  Oldest PR Wait Time     : {summary['oldest_wait_minutes']}m / {bt['max_wait_minutes']:g}m timeout"
    )
    print(f"  Packaged Today          : {summary['packaged_today']} story folder(s) (Total: {summary['packaged_total']})")
    print(f"  Duplicates Skipped Today: {summary['duplicates_skipped_today']} (0 LLM tokens spent)")
    print(f"  Routed to needs_check/  : {summary['needs_check_today']} item(s) today")
    print(
        f"  Free-Tier API Today     : {summary['api_calls_today']} request(s) | "
        f"~{summary['est_input_tokens_today']:,} in / ~{summary['est_output_tokens_today']:,} out tokens"
    )
    return 0


def execute_single_cycle(
    *,
    skip_fetch: bool = False,
    force_flush: bool = False,
    cfg_mgr: object | None = None,
    strict_config: bool = True,
) -> int:
    """
    Core atomic pipeline cycle (safe for both `cron` `--once` and `--daemon`):
    1. Acquires `state/pipeline.lock` (exits cleanly with 0 if another cycle is active).
    2. Validates/reloads `config.json` & `.env` (`strict=True` fails closed on startup).
    3. Polls IMAP mailbox (unless `skip_fetch=True`).
    4. Checks batch trigger (`X` PRs, `Y` min timeout, daily flush, or `force_flush`)
       and runs single-shot Free-Tier editing + story-folder packaging if triggered.
    """
    from pipeline.batch_scheduler import run_pending_batches_if_triggered
    from pipeline.config_loader import ConfigManager, load_secrets
    from pipeline.ledger import ArchiveLedger
    from pipeline.mail_intake import poll_mailbox
    from pipeline.utils import ProcessLock, ensure_workspace_Skeleton, log_event

    ensure_workspace_Skeleton()
    manager = cfg_mgr if isinstance(cfg_mgr, ConfigManager) else ConfigManager()
    # Fail closed before acquiring lock if config is broken on a strict CLI run
    cfg = manager.get_config(strict=strict_config)

    with ProcessLock() as acquired:
        if not acquired:
            log_event("LOCK_BUSY", "Another OpenDesk_Subbing instance is currently running; skipping tick.", also_print=True)
            return 0

        secrets = load_secrets()
        ledger = ArchiveLedger()

        if not skip_fetch:
            poll_mailbox(config=cfg, secrets=secrets, ledger=ledger)

        _, total_failed = run_pending_batches_if_triggered(
            config=cfg,
            secrets=secrets,
            ledger=ledger,
            force_flush=force_flush,
        )
    return 1 if (force_flush and total_failed > 0) else 0


def run_daemon_loop(*, skip_fetch: bool = False) -> int:
    """Continuous background polling loop (`--daemon`) with fail-closed startup + safe hot-reload."""
    from pipeline.config_loader import ConfigManager
    from pipeline.utils import ensure_workspace_Skeleton, log_event

    ensure_workspace_Skeleton()
    cfg_mgr = ConfigManager()
    # Validate strictly on initial boot so broken config never starts silently
    _ = cfg_mgr.get_config(strict=True)
    log_event("DAEMON_START", "OpenDesk_Subbing continuous daemon started (Ctrl+C to stop)", also_print=True)

    first_tick = True
    try:
        while True:
            try:
                execute_single_cycle(
                    skip_fetch=skip_fetch,
                    force_flush=False,
                    cfg_mgr=cfg_mgr,
                    strict_config=first_tick,
                )
                first_tick = False
            except Exception as exc:
                log_event("CYCLE_ERROR", f"Unhandled error in daemon cycle: {exc!r}", also_print=True)

            interval = max(
                15,
                int(cfg_mgr.get_config(strict=False)["mailbox"]["poll_interval_seconds"]),
            )
            time.sleep(interval)
    except KeyboardInterrupt:
        log_event("DAEMON_STOP", "OpenDesk_Subbing daemon stopped by user", also_print=True)
        return 0


# ---------------------------------------------------------------------------
# 4. CLI ARGUMENT PARSER
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="OpenDesk_Subbing: Automated Press Release Collection, Deduplication & Free-Tier Editing Pipeline."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--setup",
        action="store_true",
        help="1-step bootstrap: create .venv, install requirements, and create .env & config.json templates.",
    )
    mode.add_argument(
        "--doctor",
        action="store_true",
        help="Verify dependencies, LibreOffice, .env secrets, and config.json rules.",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="Run a single fetch + conditional batch cycle and exit (recommended for cron / Task Scheduler).",
    )
    mode.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuously in a loop every `poll_interval_seconds`.",
    )
    mode.add_argument(
        "--flush-now",
        action="store_true",
        help="Fetch mail and immediately edit ALL queued PRs in workspace/unedited/ (ignores X=5 and wait timer).",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Print current queue count, packaged count, and today's Free-Tier API usage.",
    )
    mode.add_argument(
        "--install-cron",
        action="store_true",
        help="Install an automatic `--once` schedule in user crontab (Linux/macOS) or Task Scheduler (Windows).",
    )
    mode.add_argument(
        "--uninstall-cron",
        action="store_true",
        help="Remove the automatic schedule installed by --install-cron.",
    )
    mode.add_argument(
        "--stage-manual",
        action="store_true",
        help="Internal hook for manual OpenCode `/edit-prs`: stage next batch into state/.staging/batch_in.txt.",
    )
    mode.add_argument(
        "--commit-manual",
        action="store_true",
        help="Internal hook for manual OpenCode `/edit-prs`: package state/.staging/batch_out.txt.",
    )

    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="Skip IMAP polling (process local workspace/unedited/ queue only).",
    )
    parser.add_argument(
        "--cron-minutes",
        type=int,
        default=3,
        help="Polling interval in minutes when used with --install-cron (default: 3).",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    # `--setup` and `--install-cron`/`--uninstall-cron` need only Python stdlib
    if args.setup:
        return run_first_time_setup()
    if args.install_cron:
        return install_os_schedule(args.cron_minutes)
    if args.uninstall_cron:
        return uninstall_os_schedule()

    # Ensure `.venv` dependencies (`python-docx` + `pymupdf`) are active for all runtime commands
    ensure_venv_for_runtime()
    from pipeline.config_loader import ConfigError

    try:
        if args.doctor:
            return run_doctor()
        if args.status:
            return print_status()
        if args.stage_manual:
            from pipeline.batch_scheduler import stage_next_slice_for_manual_agent
            from pipeline.config_loader import ConfigManager
            from pipeline.ledger import ArchiveLedger
            from pipeline.utils import ProcessLock, ensure_workspace_Skeleton

            ensure_workspace_Skeleton()
            with ProcessLock() as acquired:
                if not acquired:
                    print("STATUS: LOCK_BUSY")
                    return 1
                return stage_next_slice_for_manual_agent(
                    ConfigManager().get_config(strict=True), ArchiveLedger()
                )
        if args.commit_manual:
            from pipeline.batch_scheduler import commit_staged_slice_from_manual_agent
            from pipeline.ledger import ArchiveLedger
            from pipeline.utils import ProcessLock, ensure_workspace_Skeleton

            ensure_workspace_Skeleton()
            with ProcessLock() as acquired:
                if not acquired:
                    print("STATUS: LOCK_BUSY")
                    return 1
                return commit_staged_slice_from_manual_agent(ArchiveLedger())
        if args.daemon:
            return run_daemon_loop(skip_fetch=args.no_fetch)
        if args.flush_now:
            return execute_single_cycle(skip_fetch=args.no_fetch, force_flush=True)

        # Default / `--once`: execute one clean atomic cycle
        return execute_single_cycle(skip_fetch=args.no_fetch, force_flush=False)
    except ConfigError as cerr:
        print(f"CONFIG_ERROR: {cerr}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
run_pipeline.py — OpenDesk_Subbing v2 Single-Command Launcher & CLI
===================================================================
Usage:
  python3 run_pipeline.py                  # Launch local Web Desk (http://127.0.0.1:8765)
  python3 run_pipeline.py --lan            # Share on newsroom LAN (0.0.0.0 + shared Desk PIN)
  python3 run_pipeline.py --once           # Run 1 headless IMAP fetch + conditional batch cycle
  python3 run_pipeline.py --flush-now      # Fetch + immediately edit ALL queued PRs
  python3 run_pipeline.py --status         # Print queue & Free-Tier usage summary
  python3 run_pipeline.py --doctor         # Verify Python packages, LibreOffice, .env & config
  python3 run_pipeline.py --setup          # Create .venv, install deps, bootstrap .env & config.json
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser

PROJECT_ROOT = Path(__file__).resolve().parent
VENV_DIR = PROJECT_ROOT / ".venv"


def _console(message: str, *, err: bool = False) -> None:
    """Print strictly ASCII-safe text so Windows cp1252 consoles never crash."""
    safe = message.encode("ascii", errors="replace").decode("ascii")
    print(safe, file=sys.stderr if err else sys.stdout, flush=True)


def _venv_python_path() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _has_required_packages() -> bool:
    try:
        import docx  # noqa: F401
        import fastapi  # noqa: F401
        import filelock  # noqa: F401
        import httpx  # noqa: F401
        import pymupdf  # noqa: F401
        import uvicorn  # noqa: F401

        return True
    except ImportError:
        return False


def ensure_venv_for_runtime() -> None:
    """Prefer `.venv` whenever present; otherwise verify required packages in active Python."""
    venv_py = _venv_python_path()
    if (
        venv_py.is_file()
        and Path(sys.prefix).resolve() != VENV_DIR.resolve()
        and os.environ.get("OPENDESK_VENV_REEXEC") != "1"
    ):
        env = {**os.environ, "OPENDESK_VENV_REEXEC": "1"}
        res = subprocess.run([str(venv_py), *sys.argv], env=env, check=False)
        sys.exit(res.returncode)
    if _has_required_packages():
        return
    _console(
        "ERROR: Missing required packages. Run `python3 run_pipeline.py --setup` first.",
        err=True,
    )
    sys.exit(1)


def run_first_time_setup() -> int:
    """Create `.venv`, install `requirements.txt`, and bootstrap `.env` + `config.json`."""
    _console("=== OpenDesk_Subbing v2 Setup ===")
    venv_py = _venv_python_path()
    if not venv_py.is_file():
        _console(f"Creating virtual environment in {VENV_DIR} ...")
        subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)], check=True)

    req_file = PROJECT_ROOT / "requirements.txt"
    _console("Installing Python dependencies ...")
    subprocess.run([str(venv_py), "-m", "pip", "install", "-r", str(req_file)], check=True)

    env_file = PROJECT_ROOT / ".env"
    env_example = PROJECT_ROOT / ".env.example"
    if not env_file.is_file() and env_example.is_file():
        shutil.copy2(str(env_example), str(env_file))
        if os.name != "nt":
            os.chmod(env_file, 0o600)
        _console("Created .env from .env.example (fill in IMAP & Gemini/OpenRouter keys).")

    cfg_file = PROJECT_ROOT / "config.json"
    cfg_example = PROJECT_ROOT / "config.example.json"
    if not cfg_file.is_file() and cfg_example.is_file():
        shutil.copy2(str(cfg_example), str(cfg_file))
        if os.name != "nt":
            os.chmod(cfg_file, 0o600)
        _console("Created config.json from config.example.json.")

    _console("Setup complete. Run `python3 run_pipeline.py` to open the Web Desk.")
    return 0


def run_doctor() -> int:
    from pipeline.config import ConfigManager, load_secrets, mask_email
    from pipeline.extractor import find_libreoffice
    from pipeline.store import DeskStore
    from pipeline.utils import (
        ensure_runtime_dirs,
        get_paths,
        is_file_group_or_world_accessible,
    )

    ensure_runtime_dirs()
    paths = get_paths()
    _ = DeskStore()
    cfg_mgr = ConfigManager()
    cfg = cfg_mgr.get_config(strict=True)
    secrets = load_secrets()
    soffice = find_libreoffice(cfg["intake_and_conversion"].get("libreoffice_custom_path", ""))

    _console("=== OpenDesk_Subbing v2 Diagnostics ===")
    _console(f"  Python Interpreter : {sys.executable} ({sys.version.split()[0]})")
    _console("  Python Packages    : OK (fastapi, uvicorn, httpx, filelock, python-docx, pymupdf)")
    _console(
        f"  LibreOffice (.doc) : {'OK (' + soffice + ')' if soffice else 'MISSING (optional; needed for legacy .doc/.rtf)'}"
    )

    env_perm = (
        " [WARNING: chmod 600 .env]"
        if is_file_group_or_world_accessible(paths.env_file)
        else " (permissions OK)"
    )
    _console(f"  .env File          : {'Present' + env_perm if paths.env_file.is_file() else 'Missing (configure in UI Settings or --setup)'}")
    _console(
        f"  IMAP Credentials   : {'Configured (' + mask_email(secrets.email_address) + ')' if secrets.has_valid_imap() else 'NOT SET'}"
    )
    providers = [p for p, ok in (("Gemini", bool(secrets.gemini_api_key)), ("OpenRouter", bool(secrets.openrouter_api_key))) if ok]
    _console(f"  LLM API Keys       : {', '.join(providers) if providers else 'NOT SET'}")
    _console(f"  Config Source      : {cfg_mgr.describe_source()}")
    _console(f"  Whitelisted Senders: {len(cfg['filtering']['allowed_senders'])}")
    bt = cfg["batch_trigger"]
    _console(
        f"  Batch Trigger      : {bt['batch_trigger_count']} PRs OR {bt['max_wait_minutes']:g}m timeout "
        f"(daily flushes: {', '.join(bt['daily_flush_times']) or 'none'})"
    )
    return 0


def print_status() -> int:
    from pipeline.config import ConfigManager
    from pipeline.store import DeskStore
    from pipeline.utils import ensure_runtime_dirs

    ensure_runtime_dirs()
    cfg_mgr = ConfigManager()
    cfg = cfg_mgr.get_config(strict=True)
    summary = DeskStore().get_status_summary()
    bt = cfg["batch_trigger"]

    _console(f"=== OpenDesk_Subbing Status ({summary['date']}) ===")
    _console(f"  Config Source      : {cfg_mgr.describe_source()}")
    _console(f"  Queued for Edit    : {summary['queued_count']} / {bt['batch_trigger_count']} PR(s) ({summary['queued_words']} words)")
    _console(f"  Oldest Queue Wait  : {summary['oldest_wait_minutes']}m / {bt['max_wait_minutes']:g}m")
    _console(f"  Ready in Inbox     : {summary['ready_count']} (Edited today: {summary['ready_today']})")
    _console(f"  Published          : {summary['published_count']}")
    _console(f"  Needs Check        : {summary['needs_check_count']} (Today: {summary['needs_check_today']})")
    _console(f"  Duplicates Skipped : {summary['duplicates_skipped_today']} today (0 tokens)")
    _console(
        f"  LLM Usage Today    : {summary['api_calls_today']} call(s) | "
        f"~{summary['est_input_tokens_today']:,} in / ~{summary['est_output_tokens_today']:,} out tokens"
    )
    return 0


def execute_single_cycle(*, skip_fetch: bool = False, force_flush: bool = False) -> int:
    from pipeline.config import ConfigManager, load_secrets
    from pipeline.scheduler import run_cycle
    from pipeline.store import DeskStore
    from pipeline.utils import ProcessLock, ensure_runtime_dirs, log_event

    ensure_runtime_dirs()
    cfg = ConfigManager().get_config(strict=True)

    with ProcessLock() as acquired:
        if not acquired:
            log_event("LOCK_BUSY", "Another OpenDesk instance is running; skipping tick.", also_print=True)
            return 0
        secrets = load_secrets()
        store = DeskStore()
        res = run_cycle(
            config=cfg,
            secrets=secrets,
            store=store,
            skip_fetch=skip_fetch,
            force_flush=force_flush,
        )
    return 1 if (force_flush and int(res.get("failed", 0)) > 0) else 0


def _detect_lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return None


def run_web_server(*, lan: bool = False, port: int = 8765, skip_fetch: bool = False, no_open: bool = False) -> int:
    import uvicorn
    from pipeline.web import create_app

    host = "0.0.0.0" if lan else "127.0.0.1"
    app = create_app(lan_mode=lan, enable_poller=True, skip_fetch=skip_fetch)
    url = f"http://127.0.0.1:{port}"

    _console(f"OpenDesk Subbing Web Desk running at {url}")
    if app.state.boot_config_error:
        _console(f"WARNING: config.json error ({app.state.boot_config_error}) - fix in UI Settings.")
    if lan:
        lan_ip = _detect_lan_ip()
        lan_url = f"http://{lan_ip}:{port}" if lan_ip else f"http://<your-lan-ip>:{port}"
        pin = app.state.active_pin
        source_note = "(auto-generated for this session; set DESK_PIN in .env to persist)" if app.state.pin_autogenerated else "(loaded from DESK_PIN in .env)"
        _console(f"LAN mode enabled: {lan_url} (listening on 0.0.0.0:{port}). Shared Desk PIN: {pin} {source_note}")

    if not no_open and not lan:
        def _open_browser() -> None:
            time.sleep(0.8)
            try:
                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open_browser, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="OpenDesk_Subbing v2: Automated Press Release Intake, Dedup & Local Web Subbing Desk."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", action="store_true", help="Launch the local Web Desk UI (default).")
    mode.add_argument("--once", action="store_true", help="Run one headless fetch + batch cycle and exit.")
    mode.add_argument("--flush-now", action="store_true", help="Fetch mail and immediately edit all queued PRs.")
    mode.add_argument("--status", action="store_true", help="Print queue and Free-Tier API usage summary.")
    mode.add_argument("--doctor", action="store_true", help="Verify environment, LibreOffice, .env, and config.json.")
    mode.add_argument("--setup", action="store_true", help="Create .venv, install dependencies, and bootstrap templates.")

    parser.add_argument("--lan", action="store_true", help="Bind 0.0.0.0 and require a shared Desk PIN (with --serve).")
    parser.add_argument("--port", type=int, default=8765, help="Port for the Web Desk server (default: 8765).")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open the browser on startup.")
    parser.add_argument("--no-fetch", action="store_true", help="Skip IMAP polling (manual/local queue only).")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.setup:
        return run_first_time_setup()

    ensure_venv_for_runtime()
    from pipeline.config import ConfigError

    try:
        if args.doctor:
            return run_doctor()
        if args.status:
            return print_status()
        if args.once:
            return execute_single_cycle(skip_fetch=args.no_fetch, force_flush=False)
        if args.flush_now:
            return execute_single_cycle(skip_fetch=args.no_fetch, force_flush=True)
        return run_web_server(
            lan=args.lan,
            port=args.port,
            skip_fetch=args.no_fetch,
            no_open=args.no_open,
        )
    except ConfigError as cerr:
        _console(f"CONFIG_ERROR: {cerr}", err=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())

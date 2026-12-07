"""
pipeline/config_loader.py — Private `.env` Secrets & Hot-Reloaded `config.json` Loader
======================================================================================
Separates sensitive credentials (`.env`) from operational newsroom rules (`config.json`):
- `.env` holds IMAP credentials and LLM API keys (`GEMINI_API_KEY`, `OPENROUTER_API_KEY`).
- `config.json` holds sender whitelists/blacklists, `X=5` batch triggers, `45m` timeouts,
  deduplication thresholds, and the Free-Tier model failover chain.
- If a user edits `config.json` while `--daemon` is running and makes a temporary JSON
  syntax error, `ConfigManager` logs a warning and keeps using the last valid config.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any

from .utils import (
    CONFIG_EXAMPLE_FILE,
    CONFIG_FILE,
    ENV_FILE,
    log_event,
)

# Default configuration dictionary (matches `config.example.json`)
DEFAULT_CONFIG: dict[str, Any] = {
    "mailbox": {
        "poll_interval_seconds": 180,
        "lookback_days": 5,
        "imap_folder": "INBOX",
        "leave_untouched_in_inbox": True,
        "optional_move_to_folder": "",
    },
    "filtering": {
        "allowed_senders": [],
        "blocked_senders": [],
        "blocked_domains": [],
        "blocked_subject_keywords": ["invoice", "quotation", "rate card", "unsubscribe"],
        "inspect_forwarded_headers": True,
    },
    "intake_and_conversion": {
        "prioritise_english": True,
        "accept_email_body_when_no_doc_attached": True,
        "surface_email_body_notes_threshold_words": 8,
        "doc_extensions": [".docx", ".doc", ".pdf", ".txt", ".rtf", ".odt"],
        "image_extensions": [".jpg", ".jpeg", ".png", ".webp"],
        "min_image_size_kb": 15,
        "min_image_width_px": 250,
        "min_image_height_px": 250,
        "skip_attachment_name_keywords": [
            "bijoy", "sutonny", "logo", "icon", "signature", "banner", "badge"
        ],
        "libreoffice_custom_path": "",
    },
    "deduplication": {
        "shingle_size_words": 4,
        "exact_or_format_dup_threshold": 0.85,
        "same_event_anchor_threshold": 0.55,
        "shingle_lookback_days": 30,
        "same_event_lookback_days": 3,
        "rescue_new_photos_from_duplicates": True,
    },
    "batch_trigger": {
        "batch_trigger_count": 2,
        "max_wait_minutes": 3,
        "daily_flush_times": ["17:00", "21:30"],
        "max_prs_per_llm_call": 8,
        "max_words_per_llm_call": 5500,
        "solo_pr_word_threshold": 3000,
        "max_words_single_pr": 15000,
        "cooldown_seconds_between_calls": 65,
    },
    "llm_providers": {
        "request_timeout_seconds": 180,
        "temperature": 0.1,
        "max_output_tokens": 8192,
        "max_retries_per_model": 2,
        "model_chain": [
            {"provider": "gemini", "model": "gemini-2.5-flash"},
            {"provider": "gemini", "model": "gemini-2.5-flash-lite"},
            {"provider": "openrouter", "model": "google/gemini-2.0-flash-exp:free"},
        ],
    },
}


@dataclass
class Secrets:
    """Sensitive credentials loaded from `.env` and OS environment variables."""

    imap_host: str
    imap_port: int
    email_address: str
    email_password: str
    imap_ssl_verify: bool
    gemini_api_key: str
    openrouter_api_key: str

    def has_valid_imap(self) -> bool:
        """Check whether IMAP credentials are set to real (non-placeholder) values."""
        if not self.imap_host or not self.email_address or not self.email_password:
            return False
        placeholders = ("example.com", "your_16_char", "your_mailbox", "xxxx")
        combined = f"{self.imap_host} {self.email_address} {self.email_password}".lower()
        return not any(ph in combined for ph in placeholders)

    def has_any_llm_key(self) -> bool:
        """Check whether at least one Free-Tier LLM key is configured."""
        return bool(self.gemini_api_key or self.openrouter_api_key)


def parse_env_file(env_path: Path = ENV_FILE) -> dict[str, str]:
    """Read key=value pairs from `.env` (UTF-8), letting real OS env vars override."""
    values: dict[str, str] = {}
    if env_path.is_file():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            values[key] = val

    tracked_keys = (
        "IMAP_HOST",
        "IMAP_PORT",
        "EMAIL_ADDRESS",
        "EMAIL_PASSWORD",
        "EMAIL_APP_PASSWORD",
        "IMAP_SSL_VERIFY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
    )
    for key in tracked_keys:
        if os.environ.get(key):
            values[key] = os.environ[key]

    return values


def load_secrets(env_path: Path = ENV_FILE) -> Secrets:
    """Load and normalize credentials from `.env`."""
    raw = parse_env_file(env_path)
    password = raw.get("EMAIL_PASSWORD") or raw.get("EMAIL_APP_PASSWORD", "")
    # Google App Passwords are often copied with spaces (`xxxx xxxx xxxx xxxx`)
    if "gmail" in raw.get("IMAP_HOST", "").lower():
        password = password.replace(" ", "")

    try:
        port = int(raw.get("IMAP_PORT", "993") or "993")
    except ValueError:
        port = 993

    verify_ssl = str(raw.get("IMAP_SSL_VERIFY", "1")).strip().lower() not in ("0", "false", "no")

    return Secrets(
        imap_host=raw.get("IMAP_HOST", "").strip(),
        imap_port=port,
        email_address=raw.get("EMAIL_ADDRESS", "").strip(),
        email_password=password.strip(),
        imap_ssl_verify=verify_ssl,
        gemini_api_key=raw.get("GEMINI_API_KEY", "").strip(),
        openrouter_api_key=raw.get("OPENROUTER_API_KEY", "").strip(),
    )


def _deep_merge(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge user `config.json` values onto `DEFAULT_CONFIG`."""
    merged: dict[str, Any] = {}
    for key, default_val in defaults.items():
        if key in overrides:
            override_val = overrides[key]
            if isinstance(default_val, dict) and isinstance(override_val, dict):
                merged[key] = _deep_merge(default_val, override_val)
            else:
                merged[key] = override_val
        else:
            merged[key] = json.loads(json.dumps(default_val))
    # Preserve any extra custom keys the user placed in overrides
    for extra_k, extra_v in overrides.items():
        if extra_k not in merged:
            merged[extra_k] = extra_v
    return merged


def _normalize_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Normalize email lists, extensions, and numeric bounds for safe downstream use."""
    filt = cfg["filtering"]
    # Strip placeholder `@example.com` addresses from active whitelist so users know if whitelist is empty
    filt["allowed_senders"] = [
        s.strip().lower()
        for s in filt.get("allowed_senders", [])
        if s and s.strip() and not s.strip().lower().endswith("@example.com")
    ]
    filt["blocked_senders"] = [
        s.strip().lower()
        for s in filt.get("blocked_senders", [])
        if s and s.strip() and not s.strip().lower().endswith("@example.com")
    ]
    filt["blocked_domains"] = [
        d.strip().lower().lstrip("@")
        for d in filt.get("blocked_domains", [])
        if d and d.strip() and not d.strip().lower().endswith(".example")
    ]
    filt["blocked_subject_keywords"] = [
        kw.strip().lower()
        for kw in filt.get("blocked_subject_keywords", [])
        if kw and kw.strip()
    ]

    intake = cfg["intake_and_conversion"]
    intake["doc_extensions"] = [
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in intake.get("doc_extensions", [])
        if ext and ext.strip()
    ]
    intake["image_extensions"] = [
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in intake.get("image_extensions", [])
        if ext and ext.strip()
    ]
    intake["skip_attachment_name_keywords"] = [
        kw.strip().lower()
        for kw in intake.get("skip_attachment_name_keywords", [])
        if kw and kw.strip()
    ]

    bt = cfg["batch_trigger"]
    bt["batch_trigger_count"] = max(1, int(bt.get("batch_trigger_count", 5)))
    bt["max_wait_minutes"] = max(1, int(bt.get("max_wait_minutes", 45)))
    bt["max_prs_per_llm_call"] = max(1, int(bt.get("max_prs_per_llm_call", 8)))
    bt["max_words_per_llm_call"] = max(500, int(bt.get("max_words_per_llm_call", 5500)))

    return cfg


class ConfigManager:
    """
    Loads `config.json` (falling back to `config.example.json` or `DEFAULT_CONFIG`)
    and hot-reloads it whenever the file's modification timestamp changes.
    """

    def __init__(self, config_path: Path = CONFIG_FILE) -> None:
        self.config_path = config_path
        self._last_mtime_ns: int | None = None
        self._cached_config: dict[str, Any] = _normalize_config(
            json.loads(json.dumps(DEFAULT_CONFIG))
        )

    def get_config(self) -> dict[str, Any]:
        """Return the latest valid configuration dictionary."""
        source = self.config_path
        if not source.is_file() and CONFIG_EXAMPLE_FILE.is_file():
            source = CONFIG_EXAMPLE_FILE

        if not source.is_file():
            return self._cached_config

        try:
            mtime_ns = source.stat().st_mtime_ns
            if self._last_mtime_ns == mtime_ns:
                return self._cached_config

            raw_obj = json.loads(source.read_text(encoding="utf-8"))
            if not isinstance(raw_obj, dict):
                raise ValueError("Root of config.json must be a JSON object {...}")

            merged = _deep_merge(DEFAULT_CONFIG, raw_obj)
            self._cached_config = _normalize_config(merged)
            self._last_mtime_ns = mtime_ns
        except Exception as exc:
            log_event(
                "CONFIG_WARN",
                f"Failed parsing {source.name} ({exc}); keeping previous valid config in memory.",
                also_print=True,
            )

        return self._cached_config

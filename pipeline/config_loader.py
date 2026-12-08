"""
pipeline/config_loader.py — Fail-Closed Schema Validator & Hot-Reloaded Config Loader
=====================================================================================
Security-First & Clean-Code Principles:
1. **Single Source of Truth (SSOT):** `DEFAULT_CONFIG` matches `config.example.json`
   1:1 (`X = 5`, `Y = 45`). All runtime overrides live strictly in gitignored `config.json`.
2. **Fail-Closed Startup (OWASP Fail Securely):** Missing `config.json`, JSON syntax
   errors (e.g. trailing commas), unknown/misspelled keys, or invalid value types
   immediately raise `ConfigError` on startup instead of silently falling back to defaults.
3. **Strict Type Validation:** Booleans must be true JSON booleans (`true`/`false`,
   never string `"false"`), integers reject `bool` subclasses, `max_wait_minutes`
   supports `int | float >= 0` (allowing `0` or sub-minute test timeouts), and sender
   email syntax + `HH:MM` schedule slots are strictly validated.
4. **Resilient Mid-Run Hot-Reload:** Only after an initial valid startup (`strict=True`)
   may an active `--daemon` keep its last validated config if a mid-edit reload fails.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from .utils import (
    CONFIG_FILE,
    ENV_FILE,
    get_paths,
    log_event,
)

EMAIL_BASIC_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HHMM_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ConfigError(ValueError):
    """Raised when `config.json` is missing, unreadable, or violates schema/type rules."""


# Single Source of Truth schema defaults (must match `config.example.json` 1:1)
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
        "batch_trigger_count": 5,
        "max_wait_minutes": 45,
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
            {"provider": "openrouter", "model": "openrouter/free"},
        ],
    },
}


# ---------------------------------------------------------------------------
# 1. `.env` SECRETS LOADER
# ---------------------------------------------------------------------------
@dataclass
class Secrets:
    """Sensitive credentials loaded strictly from `.env` and OS environment variables."""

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


def _parse_env_value(raw_val: str) -> str:
    """Unwrap a matching outer quote pair or strip unquoted `#` inline comments."""
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] in ('"', "'"):
        quote = val[0]
        end = val.find(quote, 1)
        return val[1:end] if end != -1 else val[1:]
    return re.split(r"\s+#", val, maxsplit=1)[0].strip()


def parse_env_file(env_path: Path | None = None) -> dict[str, str]:
    """Read key=value pairs from `.env` (UTF-8), letting real OS env vars override."""
    target_env = env_path if env_path is not None else get_paths().env_file
    values: dict[str, str] = {}
    if target_env.is_file():
        for raw_line in target_env.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = _parse_env_value(val)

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


def load_secrets(env_path: Path | None = None) -> Secrets:
    """Load and normalize credentials from `.env`."""
    raw = parse_env_file(env_path)
    password = raw.get("EMAIL_PASSWORD") or raw.get("EMAIL_APP_PASSWORD", "")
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


# ---------------------------------------------------------------------------
# 2. STRICT SCHEMA, TYPE & BOUNDS VALIDATOR (`validate_and_normalize_config`)
# ---------------------------------------------------------------------------
def _require_bool(val: Any, path: str) -> bool:
    """Require an actual JSON boolean (`true`/`false`), rejecting strings like `'false'`."""
    if not isinstance(val, bool):
        raise ConfigError(
            f"Invalid type for '{path}': expected JSON boolean (true/false), got {type(val).__name__} ({val!r})"
        )
    return val


def _require_int(val: Any, path: str, *, min_val: int | None = None, max_val: int | None = None) -> int:
    """Require an actual JSON integer (rejecting `bool`, which subclasses `int` in Python)."""
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(
            f"Invalid type for '{path}': expected integer, got {type(val).__name__} ({val!r})"
        )
    if min_val is not None and val < min_val:
        raise ConfigError(f"Out-of-range '{path}': {val} is below minimum {min_val}")
    if max_val is not None and val > max_val:
        raise ConfigError(f"Out-of-range '{path}': {val} exceeds maximum {max_val}")
    return val


def _require_number(
    val: Any,
    path: str,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
) -> int | float:
    """Require an integer or float (rejecting `bool`), preserving clean `int` when whole."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(
            f"Invalid type for '{path}': expected number, got {type(val).__name__} ({val!r})"
        )
    if not math.isfinite(val):
        raise ConfigError(f"Out-of-range '{path}': non-finite number ({val!r}) is not allowed")
    if min_val is not None and val < min_val:
        raise ConfigError(f"Out-of-range '{path}': {val} is below minimum {min_val}")
    if max_val is not None and val > max_val:
        raise ConfigError(f"Out-of-range '{path}': {val} exceeds maximum {max_val}")
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return val


def _require_str(val: Any, path: str, *, allow_empty: bool = True) -> str:
    if not isinstance(val, str):
        raise ConfigError(
            f"Invalid type for '{path}': expected string, got {type(val).__name__} ({val!r})"
        )
    cleaned = val.strip()
    if not allow_empty and not cleaned:
        raise ConfigError(f"'{path}' cannot be empty")
    return cleaned


def _require_str_list(val: Any, path: str) -> list[str]:
    if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
        raise ConfigError(f"Invalid type for '{path}': expected list of strings")
    return [x.strip() for x in val if x.strip()]


def _strict_merge_against_schema(
    defaults: dict[str, Any],
    overrides: dict[str, Any],
    prefix: str = "",
) -> dict[str, Any]:
    """
    Merge `overrides` onto `defaults` while REJECTING any unknown/misspelled keys.
    Prevents typos like `batch_trigger.wait_minutes` or `filtering.allowed_sender`
    from being silently ignored.
    """
    unknown_keys = set(overrides.keys()) - set(defaults.keys())
    if unknown_keys:
        bad = sorted(unknown_keys)[0]
        full_key = f"{prefix}.{bad}" if prefix else bad
        valid_list = ", ".join(sorted(defaults.keys()))
        raise ConfigError(
            f"Unknown configuration key '{full_key}'. Valid keys here: [{valid_list}]"
        )

    merged: dict[str, Any] = {}
    for key, default_val in defaults.items():
        sub_path = f"{prefix}.{key}" if prefix else key
        if key not in overrides:
            merged[key] = json.loads(json.dumps(default_val))
            continue

        override_val = overrides[key]
        if isinstance(default_val, dict):
            if not isinstance(override_val, dict):
                raise ConfigError(
                    f"Invalid type for '{sub_path}': expected JSON object {{...}}, got {type(override_val).__name__}"
                )
            merged[key] = _strict_merge_against_schema(default_val, override_val, prefix=sub_path)
        else:
            merged[key] = override_val

    return merged


def validate_and_normalize_config(raw_obj: Any) -> dict[str, Any]:
    """Validate `raw_obj` strictly against `DEFAULT_CONFIG` schema, types, and bounds."""
    if not isinstance(raw_obj, dict):
        raise ConfigError("Root of config.json must be a JSON object {...}")

    cfg = _strict_merge_against_schema(DEFAULT_CONFIG, raw_obj)

    # 1. Mailbox section
    mb = cfg["mailbox"]
    mb["poll_interval_seconds"] = _require_int(
        mb["poll_interval_seconds"], "mailbox.poll_interval_seconds", min_val=15, max_val=86400
    )
    mb["lookback_days"] = _require_int(
        mb["lookback_days"], "mailbox.lookback_days", min_val=1, max_val=90
    )
    mb["imap_folder"] = _require_str(mb["imap_folder"], "mailbox.imap_folder", allow_empty=False)
    mb["leave_untouched_in_inbox"] = _require_bool(
        mb["leave_untouched_in_inbox"], "mailbox.leave_untouched_in_inbox"
    )
    mb["optional_move_to_folder"] = _require_str(
        mb["optional_move_to_folder"], "mailbox.optional_move_to_folder"
    )

    # 2. Filtering section (validate email syntax & strip `@example.com` template placeholders)
    filt = cfg["filtering"]
    for email_list_key in ("allowed_senders", "blocked_senders"):
        raw_emails = _require_str_list(filt[email_list_key], f"filtering.{email_list_key}")
        normalized_emails: list[str] = []
        for addr in raw_emails:
            lower_addr = addr.lower()
            if not EMAIL_BASIC_RE.match(lower_addr):
                raise ConfigError(
                    f"Invalid email address '{addr}' in 'filtering.{email_list_key}'"
                )
            if lower_addr.endswith("@example.com") or lower_addr.endswith(".example"):
                continue
            normalized_emails.append(lower_addr)
        filt[email_list_key] = normalized_emails

    raw_domains = _require_str_list(filt["blocked_domains"], "filtering.blocked_domains")
    filt["blocked_domains"] = [
        d.lower().lstrip("@")
        for d in raw_domains
        if not d.lower().endswith(".example")
    ]
    filt["blocked_subject_keywords"] = [
        kw.lower()
        for kw in _require_str_list(
            filt["blocked_subject_keywords"], "filtering.blocked_subject_keywords"
        )
    ]
    filt["inspect_forwarded_headers"] = _require_bool(
        filt["inspect_forwarded_headers"], "filtering.inspect_forwarded_headers"
    )

    # 3. Intake & Conversion section
    intake = cfg["intake_and_conversion"]
    intake["prioritise_english"] = _require_bool(
        intake["prioritise_english"], "intake_and_conversion.prioritise_english"
    )
    intake["accept_email_body_when_no_doc_attached"] = _require_bool(
        intake["accept_email_body_when_no_doc_attached"],
        "intake_and_conversion.accept_email_body_when_no_doc_attached",
    )
    intake["surface_email_body_notes_threshold_words"] = _require_int(
        intake["surface_email_body_notes_threshold_words"],
        "intake_and_conversion.surface_email_body_notes_threshold_words",
        min_val=1,
        max_val=5000,
    )
    intake["doc_extensions"] = [
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in _require_str_list(intake["doc_extensions"], "intake_and_conversion.doc_extensions")
    ]
    intake["image_extensions"] = [
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in _require_str_list(
            intake["image_extensions"], "intake_and_conversion.image_extensions"
        )
    ]
    intake["min_image_size_kb"] = _require_int(
        intake["min_image_size_kb"], "intake_and_conversion.min_image_size_kb", min_val=0, max_val=10240
    )
    intake["min_image_width_px"] = _require_int(
        intake["min_image_width_px"], "intake_and_conversion.min_image_width_px", min_val=1, max_val=10000
    )
    intake["min_image_height_px"] = _require_int(
        intake["min_image_height_px"], "intake_and_conversion.min_image_height_px", min_val=1, max_val=10000
    )
    intake["skip_attachment_name_keywords"] = [
        kw.lower()
        for kw in _require_str_list(
            intake["skip_attachment_name_keywords"],
            "intake_and_conversion.skip_attachment_name_keywords",
        )
    ]
    intake["libreoffice_custom_path"] = _require_str(
        intake["libreoffice_custom_path"], "intake_and_conversion.libreoffice_custom_path"
    )

    # 4. Deduplication section
    dedup = cfg["deduplication"]
    dedup["shingle_size_words"] = _require_int(
        dedup["shingle_size_words"], "deduplication.shingle_size_words", min_val=2, max_val=12
    )
    dedup["exact_or_format_dup_threshold"] = float(
        _require_number(
            dedup["exact_or_format_dup_threshold"],
            "deduplication.exact_or_format_dup_threshold",
            min_val=0.1,
            max_val=1.0,
        )
    )
    dedup["same_event_anchor_threshold"] = float(
        _require_number(
            dedup["same_event_anchor_threshold"],
            "deduplication.same_event_anchor_threshold",
            min_val=0.1,
            max_val=1.0,
        )
    )
    dedup["shingle_lookback_days"] = _require_int(
        dedup["shingle_lookback_days"], "deduplication.shingle_lookback_days", min_val=1, max_val=365
    )
    dedup["same_event_lookback_days"] = _require_int(
        dedup["same_event_lookback_days"], "deduplication.same_event_lookback_days", min_val=1, max_val=90
    )
    dedup["rescue_new_photos_from_duplicates"] = _require_bool(
        dedup["rescue_new_photos_from_duplicates"],
        "deduplication.rescue_new_photos_from_duplicates",
    )

    # 5. Batch Trigger section (`X` mails & `Y` minutes)
    bt = cfg["batch_trigger"]
    bt["batch_trigger_count"] = _require_int(
        bt["batch_trigger_count"], "batch_trigger.batch_trigger_count", min_val=1, max_val=200
    )
    bt["max_wait_minutes"] = _require_number(
        bt["max_wait_minutes"], "batch_trigger.max_wait_minutes", min_val=0, max_val=10080
    )
    flush_slots = _require_str_list(bt["daily_flush_times"], "batch_trigger.daily_flush_times")
    for slot in flush_slots:
        if not HHMM_TIME_RE.match(slot):
            raise ConfigError(
                f"Invalid time '{slot}' in 'batch_trigger.daily_flush_times': expected 24h 'HH:MM'"
            )
    bt["daily_flush_times"] = flush_slots
    bt["max_prs_per_llm_call"] = _require_int(
        bt["max_prs_per_llm_call"], "batch_trigger.max_prs_per_llm_call", min_val=1, max_val=50
    )
    bt["max_words_per_llm_call"] = _require_int(
        bt["max_words_per_llm_call"], "batch_trigger.max_words_per_llm_call", min_val=500, max_val=50000
    )
    bt["solo_pr_word_threshold"] = _require_int(
        bt["solo_pr_word_threshold"], "batch_trigger.solo_pr_word_threshold", min_val=500, max_val=50000
    )
    bt["max_words_single_pr"] = _require_int(
        bt["max_words_single_pr"], "batch_trigger.max_words_single_pr", min_val=500, max_val=100000
    )
    bt["cooldown_seconds_between_calls"] = _require_number(
        bt["cooldown_seconds_between_calls"],
        "batch_trigger.cooldown_seconds_between_calls",
        min_val=0,
        max_val=3600,
    )

    # 6. LLM Providers section
    llm = cfg["llm_providers"]
    llm["request_timeout_seconds"] = _require_number(
        llm["request_timeout_seconds"], "llm_providers.request_timeout_seconds", min_val=10, max_val=900
    )
    llm["temperature"] = float(
        _require_number(llm["temperature"], "llm_providers.temperature", min_val=0.0, max_val=2.0)
    )
    llm["max_output_tokens"] = _require_int(
        llm["max_output_tokens"], "llm_providers.max_output_tokens", min_val=256, max_val=65536
    )
    llm["max_retries_per_model"] = _require_int(
        llm["max_retries_per_model"], "llm_providers.max_retries_per_model", min_val=1, max_val=10
    )

    chain = llm["model_chain"]
    if not isinstance(chain, list) or not chain:
        raise ConfigError("'llm_providers.model_chain' must be a non-empty list of {provider, model}")
    validated_chain: list[dict[str, str]] = []
    for idx, entry in enumerate(chain):
        if not isinstance(entry, dict):
            raise ConfigError(f"'llm_providers.model_chain[{idx}]' must be an object {{provider, model}}")
        extra = set(entry.keys()) - {"provider", "model"}
        if extra:
            raise ConfigError(f"Unknown key(s) {sorted(extra)} in 'llm_providers.model_chain[{idx}]'")
        prov = _require_str(entry.get("provider", ""), f"llm_providers.model_chain[{idx}].provider", allow_empty=False).lower()
        if prov not in {"gemini", "openrouter"}:
            raise ConfigError(
                f"Unsupported provider '{prov}' in 'llm_providers.model_chain[{idx}]' (expected 'gemini' or 'openrouter')"
            )
        mod = _require_str(entry.get("model", ""), f"llm_providers.model_chain[{idx}].model", allow_empty=False)
        validated_chain.append({"provider": prov, "model": mod})
    llm["model_chain"] = validated_chain

    return cfg


# ---------------------------------------------------------------------------
# 3. FAIL-CLOSED RUNTIME CONFIG MANAGER (`ConfigManager`)
# ---------------------------------------------------------------------------
class ConfigManager:
    """
    Loads and validates `config.json` with fail-closed startup semantics:
    - On startup (`strict=True`, default): raises `ConfigError` immediately if
      `config.json` is missing, malformed, or contains invalid/unknown keys.
    - On live `--daemon` hot-reload (`strict=False`): reloads whenever `config.json`
      changes on disk, preserving the last validated configuration ONLY if a mid-edit
      syntax/validation error occurs after a valid initial load.
    """

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path if config_path is not None else get_paths().config_file
        self._last_mtime_ns: int | None = None
        self._cached_config: dict[str, Any] | None = None

    def describe_source(self) -> str:
        """Return human-readable provenance string (relative path + last-modified timestamp)."""
        try:
            label = self.config_path.relative_to(get_paths().root).as_posix()
        except ValueError:
            label = self.config_path.name
        if not self.config_path.is_file():
            return f"{label} (MISSING)"
        mtime = datetime.datetime.fromtimestamp(self.config_path.stat().st_mtime).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        return f"{label} (modified {mtime})"

    def get_config(self, *, strict: bool = True) -> dict[str, Any]:
        """Load and validate `config.json`."""
        if not self.config_path.is_file():
            err = ConfigError(
                f"Missing required configuration file: {self.config_path}\n"
                "Run 'python3 run_pipeline.py --setup' to create config.json from config.example.json."
            )
            if strict or self._cached_config is None:
                raise err
            log_event("CONFIG_RELOAD_ERR", str(err), also_print=True)
            return self._cached_config

        try:
            stat = self.config_path.stat()
            if self._cached_config is not None and self._last_mtime_ns == stat.st_mtime_ns:
                return self._cached_config

            raw_text = self.config_path.read_text(encoding="utf-8")
            try:
                raw_obj = json.loads(raw_text)
            except json.JSONDecodeError as jerr:
                raise ConfigError(
                    f"JSON syntax error in {self.config_path.name} "
                    f"(line {jerr.lineno}, column {jerr.colno}): {jerr.msg}"
                ) from jerr

            validated = validate_and_normalize_config(raw_obj)
            self._cached_config = validated
            self._last_mtime_ns = stat.st_mtime_ns
            return validated

        except (ConfigError, OSError, UnicodeDecodeError) as exc:
            if strict or self._cached_config is None:
                if isinstance(exc, ConfigError):
                    raise
                raise ConfigError(f"Failed reading {self.config_path.name}: {exc}") from exc
            log_event(
                "CONFIG_RELOAD_ERR",
                f"Rejected invalid live edit to {self.config_path.name} ({exc}); keeping previous valid config.",
                also_print=True,
            )
            return self._cached_config

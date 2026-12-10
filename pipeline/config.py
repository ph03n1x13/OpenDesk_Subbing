"""
pipeline/config.py — Pydantic v2 Config Validator, Secrets & Safe Writers
=========================================================================
1. Single Source of Truth (`DeskConfig`) matching `config.example.json` 1:1.
2. Fail-closed validation (`extra="forbid"`, strict bool/int/float checks).
3. Safe `.env` reader/writer with secret masking for the Settings UI.
4. Hot-reloading `ConfigManager` with resilient fallback on mid-run syntax errors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from .utils import (
    atomic_write_text,
    get_paths,
    harden_private_file_permissions,
    log_event,
)

EMAIL_BASIC_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HHMM_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
COLLECT_SINCE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})"
    r"(?:[T ](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)([Zz]|[+-]\d{2}:?\d{2})?)?$"
)

ALLOWED_ENV_KEYS = (
    "IMAP_HOST",
    "IMAP_PORT",
    "EMAIL_ADDRESS",
    "EMAIL_PASSWORD",
    "IMAP_SSL_VERIFY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "DESK_PIN",
)


class ConfigError(ValueError):
    """Raised when `config.json` is missing, malformed, or fails validation."""


# ---------------------------------------------------------------------------
# 1. PYDANTIC V2 CONFIG SCHEMA
# ---------------------------------------------------------------------------
class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


def parse_collect_since(raw: str) -> datetime.datetime | None:
    """Parse an optional `collect_since` string into a local naive seconds-precision `datetime`."""
    if not isinstance(raw, str):
        raise ValueError(f"Expected ISO-8601 datetime string, got {type(raw).__name__}")
    s = raw.strip()
    if not s:
        return None
    m = COLLECT_SINCE_RE.match(s)
    if not m:
        raise ValueError(
            f"Invalid collect_since timestamp {raw!r}; expected YYYY-MM-DD or YYYY-MM-DDTHH:MM[:SS]"
        )
    date_part, time_part, tz_part = m.group(1), m.group(2), m.group(3)
    if time_part is None:
        d = datetime.date.fromisoformat(date_part)
        return datetime.datetime(d.year, d.month, d.day, 0, 0, 0)

    iso_str = f"{date_part}T{time_part}"
    if tz_part:
        if tz_part in ("Z", "z"):
            iso_str += "+00:00"
        elif len(tz_part) == 5:  # ±HHMM -> ±HH:MM
            iso_str += f"{tz_part[:3]}:{tz_part[3:]}"
        else:
            iso_str += tz_part
    dt = datetime.datetime.fromisoformat(iso_str)
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.replace(microsecond=0)


class MailboxConfig(_StrictModel):
    poll_interval_seconds: StrictInt = Field(default=180, ge=15, le=86400)
    lookback_days: StrictInt = Field(default=5, ge=1, le=90)
    collect_since: str = ""
    imap_folder: str = Field(default="INBOX", min_length=1)
    leave_untouched_in_inbox: StrictBool = True
    optional_move_to_folder: str = ""

    @field_validator("imap_folder", "optional_move_to_folder")
    @classmethod
    def _strip_str(cls, v: str) -> str:
        return v.strip()

    @field_validator("collect_since", mode="before")
    @classmethod
    def _validate_collect_since(cls, v: Any) -> str:
        dt = parse_collect_since(v)
        return "" if dt is None else dt.isoformat(timespec="seconds")


class FilteringConfig(_StrictModel):
    allowed_senders: list[str] = Field(default_factory=list)
    blocked_senders: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)
    blocked_subject_keywords: list[str] = Field(
        default_factory=lambda: ["invoice", "quotation", "rate card", "unsubscribe"]
    )
    inspect_forwarded_headers: StrictBool = True

    @field_validator("allowed_senders", "blocked_senders")
    @classmethod
    def _validate_emails(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        for raw in items:
            email = raw.strip().lower()
            if not email:
                continue
            if not EMAIL_BASIC_RE.match(email):
                raise ValueError(f"Invalid email address: {raw!r}")
            if email.endswith("@example.com") or email.endswith(".example"):
                continue
            if email not in out:
                out.append(email)
        return out

    @field_validator("blocked_domains")
    @classmethod
    def _validate_domains(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        for raw in items:
            dom = raw.strip().lower().lstrip("@")
            if not dom:
                continue
            if " " in dom or "@" in dom or "." not in dom:
                raise ValueError(f"Invalid domain: {raw!r}")
            if dom == "example.com" or dom.endswith(".example"):
                continue
            if dom not in out:
                out.append(dom)
        return out

    @field_validator("blocked_subject_keywords")
    @classmethod
    def _validate_keywords(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        for raw in items:
            kw = raw.strip().lower()
            if kw and kw not in out:
                out.append(kw)
        return out


class IntakeConfig(_StrictModel):
    prioritise_english: StrictBool = True
    accept_email_body_when_no_doc_attached: StrictBool = True
    surface_email_body_notes_threshold_words: StrictInt = Field(default=8, ge=1, le=5000)
    doc_extensions: list[str] = Field(
        default_factory=lambda: [".docx", ".doc", ".pdf", ".txt", ".rtf", ".odt"]
    )
    image_extensions: list[str] = Field(
        default_factory=lambda: [".jpg", ".jpeg", ".png", ".webp"]
    )
    min_image_size_kb: StrictInt = Field(default=15, ge=0, le=50000)
    min_image_width_px: StrictInt = Field(default=250, ge=1, le=10000)
    min_image_height_px: StrictInt = Field(default=250, ge=1, le=10000)
    skip_attachment_name_keywords: list[str] = Field(
        default_factory=lambda: [
            "bijoy",
            "sutonny",
            "logo",
            "icon",
            "signature",
            "banner",
            "badge",
        ]
    )
    libreoffice_custom_path: str = ""

    @field_validator("doc_extensions", "image_extensions")
    @classmethod
    def _validate_exts(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        for raw in items:
            ext = raw.strip().lower()
            if not ext:
                continue
            if not ext.startswith("."):
                ext = "." + ext
            if ext not in out:
                out.append(ext)
        if not out:
            raise ValueError("Extension list cannot be empty")
        return out

    @field_validator("skip_attachment_name_keywords")
    @classmethod
    def _normalize_skip_kw(cls, items: list[str]) -> list[str]:
        return [x.strip().lower() for x in items if x.strip()]


class DeduplicationConfig(_StrictModel):
    shingle_size_words: StrictInt = Field(default=4, ge=2, le=12)
    exact_or_format_dup_threshold: float = Field(default=0.85, ge=0.1, le=1.0)
    same_event_anchor_threshold: float = Field(default=0.55, ge=0.1, le=1.0)
    shingle_lookback_days: StrictInt = Field(default=30, ge=1, le=365)
    same_event_lookback_days: StrictInt = Field(default=3, ge=1, le=90)
    rescue_new_photos_from_duplicates: StrictBool = True

    @field_validator("exact_or_format_dup_threshold", "same_event_anchor_threshold", mode="before")
    @classmethod
    def _reject_bool_or_nonfinite(cls, v: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"Expected finite number, got {v!r}")
        return float(v)


class BatchTriggerConfig(_StrictModel):
    batch_trigger_count: StrictInt = Field(default=5, ge=1, le=200)
    max_wait_minutes: float = Field(default=45, ge=0.0, le=10080.0)
    daily_flush_times: list[str] = Field(default_factory=lambda: ["17:00", "21:30"])
    max_prs_per_llm_call: StrictInt = Field(default=8, ge=1, le=50)
    max_words_per_llm_call: StrictInt = Field(default=5500, ge=500, le=50000)
    solo_pr_word_threshold: StrictInt = Field(default=3000, ge=500, le=50000)
    max_words_single_pr: StrictInt = Field(default=15000, ge=500, le=100000)
    cooldown_seconds_between_calls: float = Field(default=65, ge=0.0, le=3600.0)

    @field_validator("max_wait_minutes", "cooldown_seconds_between_calls", mode="before")
    @classmethod
    def _reject_bool_or_nonfinite(cls, v: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"Expected finite number, got {v!r}")
        return float(v)

    @field_validator("daily_flush_times")
    @classmethod
    def _validate_slots(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        for raw in items:
            slot = raw.strip()
            if not slot:
                continue
            if not HHMM_TIME_RE.match(slot):
                raise ValueError(f"Invalid HH:MM daily flush time: {raw!r}")
            if slot not in out:
                out.append(slot)
        return out

    @model_validator(mode="after")
    def _check_word_bounds(self) -> "BatchTriggerConfig":
        if self.solo_pr_word_threshold > self.max_words_single_pr:
            raise ValueError("solo_pr_word_threshold must be <= max_words_single_pr")
        return self


class ModelEntry(_StrictModel):
    provider: Literal["gemini", "openrouter"]
    model: str = Field(min_length=1)

    @field_validator("provider", mode="before")
    @classmethod
    def _lower_provider(cls, v: Any) -> Any:
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("model")
    @classmethod
    def _strip_model(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Model name cannot be empty")
        return s


class LLMProvidersConfig(_StrictModel):
    request_timeout_seconds: float = Field(default=180, ge=5.0, le=900.0)
    temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    max_output_tokens: StrictInt = Field(default=16384, ge=512, le=65536)
    max_retries_per_model: StrictInt = Field(default=2, ge=1, le=10)
    model_chain: list[ModelEntry] = Field(
        default_factory=lambda: [
            ModelEntry(provider="gemini", model="gemini-4-hydrogen"),
            ModelEntry(provider="gemini", model="gemini-3.8-flash"),
            ModelEntry(provider="gemini", model="gemini-3.5-flash-lite"),
            ModelEntry(provider="openrouter", model="openrouter/free"),
        ]
    )

    @field_validator("request_timeout_seconds", "temperature", mode="before")
    @classmethod
    def _reject_bool_or_nonfinite(cls, v: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"Expected finite number, got {v!r}")
        return float(v)

    @field_validator("model_chain")
    @classmethod
    def _non_empty_chain(cls, items: list[ModelEntry]) -> list[ModelEntry]:
        if not items:
            raise ValueError("model_chain must contain at least one model")
        return items


class DeskConfig(_StrictModel):
    mailbox: MailboxConfig = Field(default_factory=MailboxConfig)
    filtering: FilteringConfig = Field(default_factory=FilteringConfig)
    intake_and_conversion: IntakeConfig = Field(default_factory=IntakeConfig)
    deduplication: DeduplicationConfig = Field(default_factory=DeduplicationConfig)
    batch_trigger: BatchTriggerConfig = Field(default_factory=BatchTriggerConfig)
    llm_providers: LLMProvidersConfig = Field(default_factory=LLMProvidersConfig)


DEFAULT_CONFIG: dict[str, Any] = DeskConfig().model_dump()


def validate_and_normalize_config(raw_obj: Any) -> dict[str, Any]:
    """Validate raw config dict via Pydantic v2 and return normalized dict."""
    if not isinstance(raw_obj, dict):
        raise ConfigError(
            f"Root of config.json must be a JSON object, got {type(raw_obj).__name__}"
        )
    try:
        return DeskConfig.model_validate(raw_obj).model_dump()
    except ValidationError as exc:
        msgs = []
        for err in exc.errors():
            loc = ".".join(str(x) for x in err.get("loc", ()))
            msgs.append(f"{loc}: {err.get('msg')}" if loc else str(err.get("msg")))
        raise ConfigError("Invalid config.json: " + "; ".join(msgs)) from exc


def save_config(raw_data: dict[str, Any], config_path: Path | None = None) -> dict[str, Any]:
    """Validate and atomically save `config.json` with owner-only permissions."""
    normalized = validate_and_normalize_config(raw_data)
    target = config_path if config_path is not None else get_paths().config_file
    atomic_write_text(target, json.dumps(normalized, indent=2) + "\n")
    harden_private_file_permissions(target)
    return normalized


# ---------------------------------------------------------------------------
# 2. SECRETS (`.env`) LOADER, MASKING & SAFE WRITER
# ---------------------------------------------------------------------------
@dataclass
class Secrets:
    """Sensitive credentials loaded from `.env` and OS environment variables."""

    imap_host: str
    imap_port: int
    email_address: str
    email_password: str = field(repr=False)
    imap_ssl_verify: bool = True
    gemini_api_key: str = field(default="", repr=False)
    openrouter_api_key: str = field(default="", repr=False)
    desk_pin: str = field(default="", repr=False)

    def has_valid_imap(self) -> bool:
        if not self.imap_host or not self.email_address or not self.email_password:
            return False
        placeholders = ("example.com", "your_16_char", "your_mailbox", "xxxx")
        combined = f"{self.imap_host} {self.email_address} {self.email_password}".lower()
        return not any(ph in combined for ph in placeholders)

    def has_any_llm_key(self) -> bool:
        return bool(self.gemini_api_key or self.openrouter_api_key)


def _parse_env_value(raw_val: str) -> str:
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] == '"':
        chars: list[str] = []
        i = 1
        n = len(val)
        while i < n:
            ch = val[i]
            if ch == "\\" and i + 1 < n and val[i + 1] in ('"', "\\"):
                chars.append(val[i + 1])
                i += 2
                continue
            if ch == '"':
                break
            chars.append(ch)
            i += 1
        return "".join(chars)
    if val[0] == "'":
        end = val.find("'", 1)
        return val[1:end] if end != -1 else val[1:]
    return re.split(r"\s+#", val, maxsplit=1)[0].strip()


def parse_env_file(env_path: Path | None = None) -> dict[str, str]:
    """Read key=value pairs from `.env` (UTF-8), letting OS env vars override."""
    target = env_path if env_path is not None else get_paths().env_file
    values: dict[str, str] = {}
    if target.is_file():
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = _parse_env_value(val)

    for key in ALLOWED_ENV_KEYS:
        if os.environ.get(key):
            values[key] = os.environ[key]

    return values


def load_secrets(env_path: Path | None = None) -> Secrets:
    """Load and normalize credentials from `.env`."""
    raw = parse_env_file(env_path)
    password = raw.get("EMAIL_PASSWORD", "")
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
        desk_pin=raw.get("DESK_PIN", "").strip(),
    )


def _format_env_line(key: str, value: str) -> str:
    clean = value.replace("\r", "").replace("\n", "")
    if any(ch in clean for ch in (" ", "\t", "#", '"', "'", "\\")):
        escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={clean}"


def update_env_secrets(updates: dict[str, str], env_path: Path | None = None) -> None:
    """Safely update allowed keys in `.env`, preserving comments and untouched keys."""
    target = env_path if env_path is not None else get_paths().env_file
    filtered = {k: str(v) for k, v in updates.items() if k in ALLOWED_ENV_KEYS}
    if not filtered:
        return

    existing_lines = target.read_text(encoding="utf-8").splitlines() if target.is_file() else []
    new_lines: list[str] = []
    seen_keys: set[str] = set()

    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in filtered:
                new_lines.append(_format_env_line(key, filtered[key]))
                seen_keys.add(key)
                continue
        new_lines.append(line)

    for key, val in filtered.items():
        if key not in seen_keys:
            new_lines.append(_format_env_line(key, val))

    atomic_write_text(target, "\n".join(new_lines).rstrip() + "\n")
    harden_private_file_permissions(target)


def _mask_hint(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 4:
        return "****"
    return f"...{secret[-4:]}"


def mask_email(addr: str) -> str:
    if "@" not in addr:
        return "***" if addr else ""
    local, dom = addr.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else (local[:1] or "*")
    return f"{prefix}***@{dom}"


def mask_secrets_summary(secrets: Secrets) -> dict[str, Any]:
    """Return UI-safe secret status metadata. NEVER returns raw secrets."""
    return {
        "imap_host": secrets.imap_host,
        "imap_port": secrets.imap_port,
        "email_address": secrets.email_address,
        "email_masked": mask_email(secrets.email_address),
        "imap_password_set": bool(secrets.email_password),
        "imap_ssl_verify": secrets.imap_ssl_verify,
        "imap_configured": secrets.has_valid_imap(),
        "gemini_key_set": bool(secrets.gemini_api_key),
        "gemini_key_hint": _mask_hint(secrets.gemini_api_key),
        "openrouter_key_set": bool(secrets.openrouter_api_key),
        "openrouter_key_hint": _mask_hint(secrets.openrouter_api_key),
        "llm_configured": secrets.has_any_llm_key(),
        "desk_pin_set": bool(secrets.desk_pin),
    }


# ---------------------------------------------------------------------------
# 3. FAIL-CLOSED RUNTIME CONFIG MANAGER
# ---------------------------------------------------------------------------
class ConfigManager:
    """Loads, validates, and hot-reloads `config.json`."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path if config_path is not None else get_paths().config_file
        self._last_mtime_ns: int | None = None
        self._cached_config: dict[str, Any] | None = None

    def describe_source(self) -> str:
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
        if not self.config_path.is_file():
            err = ConfigError(
                f"Missing required configuration file: {self.config_path}\n"
                "Run 'python3 run_pipeline.py --setup' to create config.json."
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

    def invalidate(self) -> None:
        self._last_mtime_ns = None
        self._cached_config = None

"""tests/test_config.py — Unit tests for Pydantic v2 config validation & secrets handling."""

from __future__ import annotations

import copy
import datetime
import json
from pathlib import Path
import tempfile
import unittest

from pipeline.config import (
    ConfigError,
    ConfigManager,
    DEFAULT_CONFIG,
    load_secrets,
    mask_secrets_summary,
    parse_collect_since,
    save_config,
    update_env_secrets,
    validate_and_normalize_config,
)
from pipeline.utils import PROJECT_ROOT, safe_filename, use_workspace_root


class ConfigTests(unittest.TestCase):
    def test_default_config_validates_cleanly(self) -> None:
        norm = validate_and_normalize_config(copy.deepcopy(DEFAULT_CONFIG))
        self.assertEqual(norm["batch_trigger"]["batch_trigger_count"], 5)
        self.assertEqual(norm["batch_trigger"]["max_wait_minutes"], 45.0)

    def test_config_example_ssot_and_placeholder_stripping(self) -> None:
        raw_example = json.loads((PROJECT_ROOT / "config.example.json").read_text(encoding="utf-8"))
        norm_example = validate_and_normalize_config(raw_example)
        self.assertEqual(norm_example["filtering"]["allowed_senders"], [])
        self.assertEqual(norm_example["filtering"]["blocked_senders"], [])
        self.assertEqual(norm_example["filtering"]["blocked_domains"], [])
        self.assertEqual(norm_example, DEFAULT_CONFIG)

    def test_env_roundtrip_with_quotes_backslashes_and_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with use_workspace_root(root):
                env_path = root / ".env"
                tricky_pw = 'ab"c d#e\\f\'g'
                update_env_secrets(
                    {
                        "IMAP_HOST": "imap.newsroom.org",
                        "EMAIL_PASSWORD": tricky_pw,
                        "DESK_PIN": "90#1\"2",
                    },
                    env_path,
                )
                sec = load_secrets(env_path)
                self.assertEqual(sec.email_password, tricky_pw)
                self.assertEqual(sec.desk_pin, '90#1"2')

    def test_safe_filename_guards_windows_reserved_device_names(self) -> None:
        self.assertTrue(safe_filename("CON.docx").startswith("_"))
        self.assertTrue(safe_filename("nul").startswith("_"))
        self.assertTrue(safe_filename("COM1.txt").startswith("_"))

    def test_rejects_unknown_keys_and_string_booleans(self) -> None:
        bad = copy.deepcopy(DEFAULT_CONFIG)
        bad["mailbox"]["typo_key"] = True
        with self.assertRaises(ConfigError):
            validate_and_normalize_config(bad)

        bad_bool = copy.deepcopy(DEFAULT_CONFIG)
        bad_bool["mailbox"]["leave_untouched_in_inbox"] = "false"
        with self.assertRaises(ConfigError):
            validate_and_normalize_config(bad_bool)

    def test_rejects_nonfinite_numbers_and_invalid_hhmm(self) -> None:
        bad_float = copy.deepcopy(DEFAULT_CONFIG)
        bad_float["llm_providers"]["temperature"] = float("nan")
        with self.assertRaises(ConfigError):
            validate_and_normalize_config(bad_float)

        bad_slot = copy.deepcopy(DEFAULT_CONFIG)
        bad_slot["batch_trigger"]["daily_flush_times"] = ["25:99"]
        with self.assertRaises(ConfigError):
            validate_and_normalize_config(bad_slot)

    def test_hot_reload_recovers_from_invalid_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with use_workspace_root(root):
                cfg_path = root / "config.json"
                save_config(DEFAULT_CONFIG, cfg_path)
                mgr = ConfigManager(cfg_path)
                first = mgr.get_config(strict=True)
                self.assertEqual(first["batch_trigger"]["batch_trigger_count"], 5)

                # Corrupt JSON live -> strict=False keeps cached valid config
                cfg_path.write_text("{ broken json", encoding="utf-8")
                fallback = mgr.get_config(strict=False)
                self.assertEqual(fallback["batch_trigger"]["batch_trigger_count"], 5)

                # Strict startup must still fail closed
                with self.assertRaises(ConfigError):
                    ConfigManager(cfg_path).get_config(strict=True)

    def test_env_update_and_secret_masking_never_leak_raw_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with use_workspace_root(root):
                env_path = root / ".env"
                env_path.write_text("# comment\nIMAP_HOST=imap.gmail.com\n", encoding="utf-8")
                update_env_secrets(
                    {
                        "EMAIL_ADDRESS": "desk@newsroom.org",
                        "EMAIL_PASSWORD": "abcd efgh ijkl mnop",
                        "GEMINI_API_KEY": "AIzaSecretTestKey9876",
                        "DESK_PIN": "482910",
                        "IGNORED_KEY": "nope",
                    },
                    env_path,
                )
                sec = load_secrets(env_path)
                self.assertEqual(sec.email_password, "abcdefghijklmnop")
                self.assertEqual(sec.desk_pin, "482910")

                masked = mask_secrets_summary(sec)
                dumped = json.dumps(masked)
                self.assertNotIn("abcdefghijklmnop", dumped)
                self.assertNotIn("AIzaSecretTestKey9876", dumped)
                self.assertNotIn("482910", dumped)
                self.assertTrue(masked["gemini_key_set"])
                self.assertEqual(masked["gemini_key_hint"], "...9876")
                self.assertTrue(masked["desk_pin_set"])

    def test_collect_since_normalization_and_validation(self) -> None:
        self.assertIsNone(parse_collect_since(""))
        self.assertIsNone(parse_collect_since("   "))

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["mailbox"]["collect_since"] = "  2026-12-10  "
        self.assertEqual(
            validate_and_normalize_config(cfg)["mailbox"]["collect_since"],
            "2026-12-10T00:00:00",
        )

        cfg["mailbox"]["collect_since"] = "2026-12-10T11:45"
        self.assertEqual(
            validate_and_normalize_config(cfg)["mailbox"]["collect_since"],
            "2026-12-10T11:45:00",
        )

        cfg["mailbox"]["collect_since"] = "2026-12-10 11:45:32"
        self.assertEqual(
            validate_and_normalize_config(cfg)["mailbox"]["collect_since"],
            "2026-12-10T11:45:32",
        )

        expected_utc_local = (
            datetime.datetime(2026, 12, 10, 5, 30, 0, tzinfo=datetime.timezone.utc)
            .astimezone()
            .replace(tzinfo=None)
            .isoformat(timespec="seconds")
        )
        for aware_raw in ("2026-12-10T05:30:00Z", "2026-12-10T11:30:00+06:00"):
            cfg["mailbox"]["collect_since"] = aware_raw
            self.assertEqual(
                validate_and_normalize_config(cfg)["mailbox"]["collect_since"],
                expected_utc_local,
            )

        for bad_val in (None, True, False, 12345, 12.5, "not-a-date", "2026-02-30", "2026/12/10"):
            bad_cfg = copy.deepcopy(DEFAULT_CONFIG)
            bad_cfg["mailbox"]["collect_since"] = bad_val
            with self.assertRaises(ConfigError):
                validate_and_normalize_config(bad_cfg)


if __name__ == "__main__":
    unittest.main()

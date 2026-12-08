"""
tests/test_config_loader.py — Focused Unit Tests for `pipeline/config_loader.py`
==================================================================================
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pipeline.config_loader import (
    DEFAULT_CONFIG,
    ConfigError,
    ConfigManager,
    load_secrets,
    parse_env_file,
    validate_and_normalize_config,
)
from pipeline.utils import use_workspace_root


class ConfigLoaderTests(unittest.TestCase):
    def test_parse_env_file_handles_inline_comments_and_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "IMAP_SSL_VERIFY=0 # self-signed cert\n"
                "EMAIL_PASSWORD='ab\"cd#12'\n"
                "GEMINI_API_KEY=\"gem-key-123\" # inline comment\n"
                "OPENROUTER_API_KEY=pass#nospace\n",
                encoding="utf-8",
            )
            with patch.dict("os.environ", {}, clear=False):
                parsed = parse_env_file(env_path)
                secrets = load_secrets(env_path)

            self.assertEqual(parsed["IMAP_SSL_VERIFY"], "0")
            self.assertFalse(secrets.imap_ssl_verify)
            self.assertEqual(parsed["EMAIL_PASSWORD"], 'ab"cd#12')
            self.assertEqual(parsed["GEMINI_API_KEY"], "gem-key-123")
            self.assertEqual(parsed["OPENROUTER_API_KEY"], "pass#nospace")

    def test_require_number_rejects_nan_and_infinity(self) -> None:
        for bad in (math.nan, math.inf, -math.inf):
            cfg = json.loads(json.dumps(DEFAULT_CONFIG))
            cfg["llm_providers"]["temperature"] = bad
            with self.assertRaises(ConfigError):
                validate_and_normalize_config(cfg)

    def test_daemon_hot_reload_survives_transient_io_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with use_workspace_root(root):
                cfg_path = root / "config.json"
                cfg_path.write_text(
                    json.dumps({"batch_trigger": {"batch_trigger_count": 4}}),
                    encoding="utf-8",
                )
                mgr = ConfigManager(cfg_path)
                initial = mgr.get_config(strict=True)
                self.assertEqual(initial["batch_trigger"]["batch_trigger_count"], 4)

                # Touch config so mtime changes, then fail read_text with transient PermissionError
                cfg_path.write_text(
                    json.dumps({"batch_trigger": {"batch_trigger_count": 7}}),
                    encoding="utf-8",
                )
                with patch.object(Path, "read_text", side_effect=PermissionError("locked")):
                    kept = mgr.get_config(strict=False)
                self.assertEqual(kept["batch_trigger"]["batch_trigger_count"], 4)


if __name__ == "__main__":
    unittest.main()

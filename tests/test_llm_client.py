"""
tests/test_llm_client.py — Offline Tests for `pipeline/llm_client.py`
=======================================================================
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pipeline.config_loader import DEFAULT_CONFIG, Secrets
from pipeline.llm_client import run_single_shot_batch
from pipeline.utils import use_workspace_root
from tests.harness import FakeLLMTransport


def _secrets() -> Secrets:
    return Secrets(
        imap_host="imap.newsroom.test",
        imap_port=993,
        email_address="intake@newsroom.org",
        email_password="secret",
        imap_ssl_verify=True,
        gemini_api_key="gemini-test-key",
        openrouter_api_key="openrouter-test-key",
    )


class LLMClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._ws_ctx = use_workspace_root(Path(self._tmp.name))
        self._ws_ctx.__enter__()

    def tearDown(self) -> None:
        self._ws_ctx.__exit__(None, None, None)
        self._tmp.cleanup()
    def test_gemini_429_failover_across_models_and_openrouter(self) -> None:
        transport = FakeLLMTransport()
        transport.queue_http_error("gemini", 429, "quota", model="gemini-2.5-flash")
        transport.queue_http_error("gemini", 429, "quota", model="gemini-2.5-flash-lite")

        prompt = (
            "<<<PR_START | id: 01 | ticket: PR-20261208-001 | lang: en | words: 25>>>\n"
            "Prime Bank launched a Tk300 crore SME credit fund in Dhaka on Tuesday.\n"
            "<<<PR_END | id: 01>>>\n"
        )
        with patch("pipeline.llm_client.urllib.request.urlopen", side_effect=transport.urlopen):
            res = run_single_shot_batch(
                prompt,
                llm_cfg=DEFAULT_CONFIG["llm_providers"],
                secrets=_secrets(),
            )

        self.assertTrue(res.success)
        self.assertEqual(res.provider, "openrouter")
        self.assertEqual(res.est_input_tokens, 420)
        self.assertEqual(res.est_output_tokens, 210)
        self.assertEqual(len(transport.calls), 3)

    def test_transient_503_retries_same_model_before_succeeding(self) -> None:
        transport = FakeLLMTransport()
        transport.queue_http_error("gemini", 503, "backend unavailable", model="gemini-2.5-flash")

        prompt = (
            "<<<PR_START | id: 01 | ticket: PR-20261208-002 | lang: en | words: 20>>>\n"
            "City Bank opened a new branch in Chattogram on Monday.\n"
            "<<<PR_END | id: 01>>>\n"
        )
        with (
            patch("pipeline.llm_client.urllib.request.urlopen", side_effect=transport.urlopen),
            patch("pipeline.llm_client.time.sleep") as sleep_mock,
        ):
            res = run_single_shot_batch(
                prompt,
                llm_cfg=DEFAULT_CONFIG["llm_providers"],
                secrets=_secrets(),
            )

        self.assertTrue(res.success)
        self.assertEqual(res.provider, "gemini")
        self.assertEqual(res.model, "gemini-2.5-flash")
        self.assertEqual(len(transport.calls), 2)
        sleep_mock.assert_called_once_with(4)

    def test_returns_failure_when_no_api_keys_configured(self) -> None:
        no_key_secrets = Secrets(
            imap_host="imap.newsroom.test",
            imap_port=993,
            email_address="intake@newsroom.org",
            email_password="secret",
            imap_ssl_verify=True,
            gemini_api_key="",
            openrouter_api_key="",
        )
        res = run_single_shot_batch(
            "<<<PR_START | id: 01 | ticket: PR-1>>>\ntest\n<<<PR_END | id: 01>>>",
            llm_cfg=DEFAULT_CONFIG["llm_providers"],
            secrets=no_key_secrets,
        )
        self.assertFalse(res.success)
        self.assertEqual(res.provider, "none")


if __name__ == "__main__":
    unittest.main()

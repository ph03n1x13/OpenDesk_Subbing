"""tests/test_llm_client.py — Unit tests for Structured JSON LLM client & failover."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import httpx

from pipeline.config import DEFAULT_CONFIG, Secrets
from pipeline.llm_client import BATCH_JSON_SCHEMA, STRUCTURED_BATCH_DIRECTIVE, run_structured_batch
from tests.harness import DeskHarness


class LLMClientTests(unittest.TestCase):
    def _sample_story(self) -> list[dict]:
        return [
            {
                "id": "PR-20261209-001",
                "detected_language": "en",
                "subject": "Apex Bank Solar MoU",
                "email_body_note": "",
                "raw_text": "Apex Bank signed a Tk5,000 crore solar MoU today in Dhaka.",
            }
        ]

    def test_gemini_sends_structured_schema_and_x_goog_api_key(self) -> None:
        with DeskHarness() as h:
            res = run_structured_batch(
                self._sample_story(),
                llm_cfg=DEFAULT_CONFIG["llm_providers"],
                secrets=Secrets("h", 993, "a@b.c", "pw", True, "gem-key-1", "or-key-2"),
                transport=h.llm.as_httpx_transport(),
            )
            self.assertTrue(res.success)
            self.assertEqual(res.provider, "gemini")
            self.assertEqual(res.model, "gemini-4-hydrogen")
            self.assertEqual(len(h.llm.calls), 1)
            call = h.llm.calls[0]
            self.assertEqual(call["headers"].get("x-goog-api-key"), "gem-key-1")
            self.assertNotIn("gem-key-1", call["url"])
            gen_cfg = call["request_json"]["generationConfig"]
            self.assertEqual(gen_cfg["responseMimeType"], "application/json")
            self.assertIn("responseJsonSchema", gen_cfg)
            self.assertEqual(gen_cfg["thinkingConfig"], {"thinkingLevel": "LOW"})
            self.assertIn("PR-20261209-001", res.stories_by_ticket)

    def test_legacy_gemini_25_keeps_thinking_budget_zero(self) -> None:
        cfg_25 = {
            **DEFAULT_CONFIG["llm_providers"],
            "model_chain": [{"provider": "gemini", "model": "gemini-2.5-flash"}],
        }
        with DeskHarness() as h:
            res = run_structured_batch(
                self._sample_story(),
                llm_cfg=cfg_25,
                secrets=Secrets("h", 993, "a@b.c", "pw", True, "gem-key-1", ""),
                transport=h.llm.as_httpx_transport(),
            )
            self.assertTrue(res.success)
            gen_cfg = h.llm.calls[0]["request_json"]["generationConfig"]
            self.assertEqual(gen_cfg["thinkingConfig"], {"thinkingBudget": 0})

    def test_429_failover_and_openrouter_json_schema_fallback(self) -> None:
        or_attempts = {"count": 0}

        def responder(provider, model, prs, req_json):
            if provider == "gemini":
                return 429, {"error": {"message": "Quota exceeded"}}
            or_attempts["count"] += 1
            if req_json.get("response_format", {}).get("type") == "json_schema":
                return 400, {"error": "Model does not support response_format json_schema"}
            # Fallback json_object with fenced JSON
            story_json = json.dumps(
                {
                    "stories": [
                        {
                            "ticket_id": prs[0]["ticket_id"],
                            "headline": "Apex Bank signs Tk5,000 crore solar deal",
                            "subhead": "",
                            "body_paragraphs": [
                                "DHAKA — Apex Bank signed a Tk5,000 crore rooftop solar deal in British English, said a press release.",
                                "The organisation said the programme will support 120 factories across Bangladesh.",
                            ],
                            "statistics": ["Tk5,000 crore"],
                            "to_check": [],
                        }
                    ]
                }
            )
            return 200, {
                "choices": [{"finish_reason": "stop", "message": {"content": f"```json\n{story_json}\n```"}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 120},
            }

        with DeskHarness(llm_responder=responder) as h, patch("pipeline.llm_client.time.sleep"):
            res = run_structured_batch(
                self._sample_story(),
                llm_cfg=DEFAULT_CONFIG["llm_providers"],
                secrets=Secrets("h", 993, "a@b.c", "pw", True, "gem-key", "or-key"),
                transport=h.llm.as_httpx_transport(),
            )
            self.assertTrue(res.success)
            self.assertEqual(res.provider, "openrouter")
            self.assertEqual(or_attempts["count"], 2)
            self.assertEqual(
                res.stories_by_ticket["PR-20261209-001"].headline,
                "Apex Bank signs Tk5,000 crore solar deal",
            )

    def test_401_skips_remaining_models_on_same_provider(self) -> None:
        def responder(provider, model, prs, _req):
            if provider == "gemini":
                return 401, {"error": "Invalid API key"}
            return 200, {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "stories": [
                                        {
                                            "ticket_id": prs[0]["ticket_id"],
                                            "headline": "Fallback OpenRouter story",
                                            "subhead": "",
                                            "body_paragraphs": [
                                                "DHAKA — An organisation confirmed a Tk500 crore programme in British English, said a press release."
                                            ],
                                            "statistics": [],
                                            "to_check": [],
                                        }
                                    ]
                                }
                            )
                        },
                    }
                ]
            }

        with DeskHarness(llm_responder=responder) as h, patch("pipeline.llm_client.time.sleep"):
            res = run_structured_batch(
                self._sample_story(),
                llm_cfg=DEFAULT_CONFIG["llm_providers"],
                secrets=Secrets("h", 993, "a@b.c", "pw", True, "bad-gem", "good-or"),
                transport=h.llm.as_httpx_transport(),
            )
            self.assertTrue(res.success)
            self.assertEqual(res.provider, "openrouter")
            gemini_calls = [c for c in h.llm.calls if c["provider"] == "gemini"]
            self.assertEqual(len(gemini_calls), 1)

    def test_schema_includes_editorial_descriptions_and_no_stale_rule_ref(self) -> None:
        item_props = BATCH_JSON_SCHEMA["properties"]["stories"]["items"]["properties"]
        self.assertIn("5W1H", item_props["to_check"]["description"])
        self.assertIn("period", item_props["statistics"]["description"])
        self.assertNotIn("Rule 8.2", STRUCTURED_BATCH_DIRECTIVE)

    def test_max_tokens_truncation_recovers_completed_stories_without_burning_retries(self) -> None:
        stories = [
            {
                "id": "PR-20261209-001",
                "detected_language": "en",
                "subject": "First PR",
                "email_body_note": "",
                "raw_text": "First press release text about Dhaka bank programme.",
            },
            {
                "id": "PR-20261209-002",
                "detected_language": "en",
                "subject": "Second PR",
                "email_body_note": "",
                "raw_text": "Second press release text about Chattogram port.",
            },
        ]

        truncated_json = (
            '{"stories": ['
            '{"ticket_id": "PR-20261209-001", "headline": "First bank launches Tk200 crore programme", '
            '"subhead": "", "body_paragraphs": ["DHAKA — First bank launched a Tk200 crore SME credit programme in British English across Bangladesh, said a press release."], '
            '"statistics": ["Tk200 crore"], "to_check": []}, '
            '{"ticket_id": "PR-20261209-002", "headline": "Second port upgrades", "body_paragraphs": ["TRUNCATED'
        )

        def responder(provider, model, prs, _req):
            return 200, {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {
                            "parts": [
                                {"text": "internal reasoning", "thought": True},
                                {"text": truncated_json},
                            ]
                        },
                    }
                ],
                "usageMetadata": {"promptTokenCount": 600, "candidatesTokenCount": 400, "thoughtsTokenCount": 80},
            }

        with DeskHarness(llm_responder=responder) as h, patch("pipeline.llm_client.time.sleep"):
            res = run_structured_batch(
                stories,
                llm_cfg=DEFAULT_CONFIG["llm_providers"],
                secrets=Secrets("h", 993, "a@b.c", "pw", True, "gem-key", ""),
                transport=h.llm.as_httpx_transport(),
            )
            self.assertTrue(res.success)
            self.assertTrue(res.truncated)
            self.assertEqual(len(h.llm.calls), 1)  # Did not retry on MAX_TOKENS
            self.assertIn("PR-20261209-001", res.stories_by_ticket)
            self.assertNotIn("PR-20261209-002", res.stories_by_ticket)
            self.assertEqual(res.est_output_tokens, 480)

    def test_per_item_validation_and_lenient_ticket_matching(self) -> None:
        stories = [
            {
                "id": "PR-20261209-001",
                "detected_language": "en",
                "subject": "First PR",
                "email_body_note": "",
                "raw_text": "First press release text.",
            },
            {
                "id": "PR-20261209-002",
                "detected_language": "en",
                "subject": "Second PR",
                "email_body_note": "",
                "raw_text": "Second press release text.",
            },
        ]

        # Item 1 has slightly decorated ticket_id; item 2 is invalid (missing body_paragraphs)
        payload = json.dumps(
            {
                "stories": [
                    {
                        "ticket_id": "Ticket PR-20261209-001",
                        "headline": "Valid first story headline",
                        "subhead": "",
                        "body_paragraphs": [
                            "DHAKA — An organisation announced a Tk300 crore programme in British English on Tuesday, said a press release."
                        ],
                        "statistics": [],
                        "to_check": [],
                    },
                    {"ticket_id": "PR-20261209-002", "headline": "Broken item"},
                ]
            }
        )

        def responder(provider, model, prs, _req):
            return 200, {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": payload}]}}],
                "usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 150},
            }

        with DeskHarness(llm_responder=responder) as h, patch("pipeline.llm_client.time.sleep"):
            res = run_structured_batch(
                stories,
                llm_cfg=DEFAULT_CONFIG["llm_providers"],
                secrets=Secrets("h", 993, "a@b.c", "pw", True, "gem-key", ""),
                transport=h.llm.as_httpx_transport(),
            )
            self.assertTrue(res.success)
            self.assertIn("PR-20261209-001", res.stories_by_ticket)
            self.assertNotIn("PR-20261209-002", res.stories_by_ticket)

    def test_safety_block_fails_fast_and_503_retries_same_model(self) -> None:
        attempts = {"n": 0}

        def responder(provider, model, prs, _req):
            attempts["n"] += 1
            if model == "gemini-4-hydrogen":
                return 200, {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]}
            if model == "gemini-3.8-flash" and attempts["n"] == 2:
                return 503, {"error": "temporarily unavailable"}
            return 200, {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "stories": [
                                                {
                                                    "ticket_id": prs[0]["ticket_id"],
                                                    "headline": "Recovered after 503 retry",
                                                    "subhead": "",
                                                    "body_paragraphs": [
                                                        "DHAKA — An organisation completed its Tk400 crore programme in British English, said a press release."
                                                    ],
                                                    "statistics": [],
                                                    "to_check": [],
                                                }
                                            ]
                                        }
                                    )
                                }
                            ]
                        },
                    }
                ]
            }

        with DeskHarness(llm_responder=responder) as h, patch("pipeline.llm_client.time.sleep"):
            res = run_structured_batch(
                self._sample_story(),
                llm_cfg={**DEFAULT_CONFIG["llm_providers"], "max_retries_per_model": 2},
                secrets=Secrets("h", 993, "a@b.c", "pw", True, "gem-key", ""),
                transport=h.llm.as_httpx_transport(),
            )
            self.assertTrue(res.success)
            self.assertEqual(res.model, "gemini-3.8-flash")
            # 1 call on gemini-4-hydrogen (fast fail on SAFETY) + 2 calls on gemini-3.8-flash (503 then 200)
            self.assertEqual(len(h.llm.calls), 3)


if __name__ == "__main__":
    unittest.main()

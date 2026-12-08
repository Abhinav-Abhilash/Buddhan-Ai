"""Unit & integration tests for Stage 3 — Fast Path & Unified Model Router."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Brain.fast_path import strip_fillers, try_fast_path
from Brain.guards import get_loop_guard
from Brain.intent_router import IntentRouter
from Brain.policy import get_approval_manager, get_policy_state
from Brain.router import (
    LatencyTracker,
    ModelRouter,
    ProviderCircuitBreaker,
    RateLimitTracker,
    compress_session_history,
)


class Stage3SpeedRouterTests(unittest.TestCase):
    def setUp(self):
        get_policy_state().clear_all()
        get_approval_manager().reset()
        get_loop_guard().clear()

    def test_01_fast_path_regex_and_fillers(self):
        self.assertEqual(strip_fillers("hey buddha can you please tell me what time is it?"), "what time is it")

        router = IntentRouter()
        with patch.object(router.engine, "classify", side_effect=AssertionError("LLM must NOT be called for fast-path!")), \
             patch("Brain.intent_router.speak_async"):
            for cmd in (
                "what time is it",
                "hey buddha please tell me today's date",
                "what is my local ip",
                "check battery",
                "how fast are you",
                "which model are you using",
            ):
                res = router.process(cmd)
                self.assertEqual(res["status"], "success", f"Failed on {cmd}: {res}")

            # Weather fast path routes to existing get_weather handler without classify()
            with patch.object(router.registry, "execute", return_value="28C Sunny"), \
                 patch.object(router.engine, "generate_tool_response", return_value="It is 28C and sunny."):
                w = router.process("weather in Kochi")
                self.assertEqual(w["status"], "success")
                self.assertEqual(w["tool"], "get_weather")

        # Non-matching falls through (returns None from try_fast_path)
        self.assertIsNone(try_fast_path("explain quantum entanglement in detail"))

    def test_02_model_ladder_yaml_and_force_strong(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rl = RateLimitTracker(db_path=os.path.join(tmpdir, "usage.db"))
            try:
                mr = ModelRouter(rate_tracker=rl)
                self.assertEqual(mr.classify_tier("hi"), "fast")
                self.assertEqual(mr.classify_tier("write a poem", task_type="email_compose"), "strong")
                self.assertEqual(mr.classify_tier("read page", task_type="deep_research_read"), "fast")
                self.assertEqual(mr.classify_tier("extract", task_type="memory_extract"), "standard")
                self.assertEqual(mr.classify_tier("what is on screen", has_image=True), "strong")

                # One-shot "use the best model for this"
                mr.set_force_strong_next(True)
                self.assertEqual(mr.classify_tier("hi"), "strong")
                self.assertEqual(mr.classify_tier("hi"), "fast")
            finally:
                rl.close()

    def test_03_circuit_breaker_and_fallback_escalation(self):
        cb = ProviderCircuitBreaker(threshold=2, cooldown=60.0)
        self.assertTrue(cb.is_available("gemini"))
        cb.record_failure("gemini")
        self.assertTrue(cb.is_available("gemini"))
        cb.record_failure("gemini")
        self.assertFalse(cb.is_available("gemini"))
        cb.record_success("gemini")
        self.assertTrue(cb.is_available("gemini"))

        with tempfile.TemporaryDirectory() as tmpdir:
            rl = RateLimitTracker(db_path=os.path.join(tmpdir, "usage2.db"))
            try:
                env = {
                    "GEMINI_API_KEY": "test_gem_key_123456",
                    "GEMINI_MODEL_FAST": "gemini-fast-env",
                    "GEMINI_MODEL_PRO": "gemini-pro-env",
                    "GROQ_API_KEY": "test_groq_key_123456",
                    "GROQ_MODEL": "groq-fast-env",
                    "BUDDHA_PROVIDER_ORDER": "gemini,groq",
                }
                mr = ModelRouter(rate_tracker=rl)
                calls = []

                def fake_call(prov, mdl, *args, **kwargs):
                    calls.append((prov, mdl))
                    if prov == "gemini" and mdl == "gemini-fast-env":
                        return "I'm not sure about that.", ""
                    if prov == "gemini":
                        raise RuntimeError("transient 503")
                    return "Clear answer from fallback.", ""

                with patch.dict(os.environ, env), \
                     patch.object(mr, "_call_provider", side_effect=fake_call):
                    resp = mr.chat([{"role": "user", "content": "hi"}], tier="fast")
                self.assertEqual(resp.content, "Clear answer from fallback.")
                self.assertEqual(resp.provider, "groq")
                self.assertEqual(resp.escalated_from, "fast")
                self.assertGreaterEqual(len(calls), 2)
            finally:
                rl.close()

    def test_04_rate_limit_80_percent_warning_and_block(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rl = RateLimitTracker(db_path=os.path.join(tmpdir, "rate.db"))
            try:
                warnings = []
                with patch.dict(os.environ, {"BUDDHA_LIMIT_GEMINI": "5"}):
                    for _ in range(4):  # 4/5 = 80%
                        rl.record_call("gemini", warn_cb=warnings.append)
                    self.assertEqual(len(warnings), 1)
                    self.assertIn("80%", warnings[0])
                    rl.record_call("gemini", warn_cb=warnings.append)
                    ok, _ = rl.can_use("gemini")
                    self.assertFalse(ok)
            finally:
                rl.close()

    def test_05_session_compression_and_latency_tracker(self):
        big_hist = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 1000} for i in range(16)]
        compressed = compress_session_history(big_hist, summarizer_fn=lambda _: "Summary of oldest 5 turns.", token_limit=3000)
        self.assertLess(len(compressed), len(big_hist))
        self.assertTrue(compressed[0]["content"].startswith("Conversation summary:"))

        lt = LatencyTracker()
        lt.record("wake", 40)
        lt.record("stt", 180)
        lt.record("route", 5)
        lt.record("llm", 320)
        lt.record("tts", 210)
        lt.commit_turn()
        rep = lt.format_report()
        self.assertIn("route: 5ms", rep)
        self.assertIn("llm: 320ms", rep)


if __name__ == "__main__":
    unittest.main(verbosity=2)

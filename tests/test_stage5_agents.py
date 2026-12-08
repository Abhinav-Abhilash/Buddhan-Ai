"""Unit & integration tests for Stage 5 — Background Tasks, Deep Research, and Plan Mode."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import Brain.background_tasks as bt_mod
from Brain.background_tasks import BackgroundTaskRunner, PlanGate, get_plan_gate
from Brain.guards import get_loop_guard
from Brain.intent_router import IntentRouter
from Brain.policy import get_approval_manager, get_policy_state
from Brain.research import run_deep_research
from Brain.router import RoutedResponse


class Stage5AgentsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "tasks_test.db")
        self.announcements = []
        self.runner = BackgroundTaskRunner(db_path=self.db_path, announce_cb=self.announcements.append)
        get_policy_state().clear_all()
        get_approval_manager().reset()
        get_loop_guard().clear()
        get_plan_gate().reset()
        get_plan_gate().set_no_plans(False)

    def tearDown(self):
        self.runner.close()
        self._tmp.cleanup()

    def test_01_background_checkpoint_crash_recovery_and_cancel(self):
        # Simulate task crashed mid-way at step 2
        tid = self.runner.create_task("deep_research", "Edge AI", total_steps=4)
        self.runner.checkpoint(tid, 2, {"subquestions": ["Q1", "Q2"], "search_hits": [{"title": "T", "url": "https://ex.com"}]}, status="running")

        observed_steps = []

        def fake_worker(task_id, r_inst, state):
            observed_steps.append(state.get("subquestions"))
            r_inst.checkpoint(task_id, 4, {**state, "done": True}, status="running")
            return "Resumed research finished cleanly.", "research/edge-ai.md"

        resumed = self.runner.resume_pending_tasks(runner_factory=lambda kind, q: fake_worker)
        self.assertEqual(resumed, 1)
        deadline = time.time() + 3.0
        while time.time() < deadline and self.runner.get_task(tid)["status"] != "done":
            time.sleep(0.05)

        tinfo = self.runner.get_task(tid)
        self.assertEqual(tinfo["status"], "done")
        self.assertEqual(tinfo["result_path"], "research/edge-ai.md")
        self.assertTrue(self.announcements)

        tid2 = self.runner.create_task("deep_research", "Temp task", total_steps=4)
        self.assertIn("Cancelled task", self.runner.cancel(tid2))
        self.assertEqual(self.runner.get_task(tid2)["status"], "cancelled")

    def test_02_deep_research_tier_routing_and_markdown_output(self):
        fake_mr = MagicMock()
        seen_task_types = []

        def fake_chat(messages, task_type=None, **kwargs):
            seen_task_types.append(task_type)
            if task_type == "plan":
                return RoutedResponse("What is X?\nHow does X scale?\nWhat are X risks?", "gemini", "pro", "strong")
            if task_type == "deep_research_read":
                return RoutedResponse("- Fact 1 from source\n- Fact 2", "gemini", "fast", "fast")
            return RoutedResponse(
                "# Research Summary\nX scales well [1].\n\n## Sources\n[1] https://example.com/x\n\n"
                "## Spoken Summary\nFirst sentence here. Second sentence here. Third sentence here.",
                "gemini", "pro", "strong"
            )

        fake_mr.chat.side_effect = fake_chat
        out_dir = Path(self._tmp.name) / "research"
        with patch("Brain.router.get_model_router", return_value=fake_mr):
            summary, rpath = run_deep_research(
                "Local AI Agents",
                search_fn=lambda q, n: [{"title": "Example Article", "url": "https://example.com/x", "snippet": "snippet"}],
                fetch_fn=lambda u: "Sample clean content about local AI agents.",
                output_dir=out_dir,
            )

        self.assertIn("deep_research_read", seen_task_types)
        self.assertIn("deep_research_write", seen_task_types)
        self.assertTrue(Path(rpath).exists())
        md = Path(rpath).read_text(encoding="utf-8")
        self.assertIn("https://example.com/x", md)
        self.assertIn("First sentence here.", summary)

    def test_03_plan_mode_selective_and_skippable(self):
        gate = PlanGate()
        # Harmless multi-step MUST NOT require Plan Mode
        self.assertFalse(gate.should_require_plan("open chrome and play music", ["open chrome", "play music"]))

        # T2+ multi-step MUST require Plan Mode
        self.assertTrue(gate.should_require_plan("check email and send whatsapp to mom", ["check email", "send whatsapp to mom"]))

        # Research MUST require Plan Mode
        self.assertTrue(gate.should_require_plan("research quantum error correction trends", ["research quantum error correction trends"]))

        # Waiting for "go ahead"
        executed = []
        p = gate.propose(["read email", "send whatsapp"], lambda: executed.append("RAN") or {"status": "success", "response": "Executed plan."})
        self.assertEqual(p["status"], "plan_pending")
        self.assertTrue(gate.is_active())
        ans = gate.handle_answer("go ahead")
        self.assertEqual(executed, ["RAN"])
        self.assertEqual(ans["status"], "success")

        # "no plans" skips Plan Mode
        gate.set_no_plans(True)
        self.assertFalse(gate.should_require_plan("check email and send whatsapp to mom", ["check email", "send whatsapp to mom"]))

    def test_04_router_task_commands(self):
        with patch.object(bt_mod, "get_task_runner", return_value=self.runner), \
             patch("Brain.intent_router.speak_async"), \
             patch("Brain.intent_router.show_results_in_popup"):
            router = IntentRouter()
            st = router.process("task status")
            self.assertEqual(st["status"], "success")
            np = router.process("no plans")
            self.assertEqual(np["status"], "success")
            self.assertTrue(get_plan_gate().is_no_plans())
            ep = router.process("enable plans")
            self.assertEqual(ep["status"], "success")
            self.assertFalse(get_plan_gate().is_no_plans())


if __name__ == "__main__":
    unittest.main(verbosity=2)

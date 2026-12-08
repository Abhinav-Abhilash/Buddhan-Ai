"""Unit tests for Stage 6: SQLite FTS5 memory store, chat recall, clipboard & personas."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import Brain.memory_store as ms_mod
from Brain.intent_router import IntentRouter
from Brain.memory_store import FTSMemoryStore, contains_sensitive_memory_data
from Brain.router import RoutedResponse


class Stage6MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "buddha_memory_fts.db"
        self.store = FTSMemoryStore(db_path=self.db_path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_01_extraction_review_keep_forget_and_sensitive_filter(self):
        self.assertTrue(contains_sensitive_memory_data("my password is supersecret"))
        self.assertTrue(contains_sensitive_memory_data("card 4111-2222-3333-4444"))
        self.assertTrue(contains_sensitive_memory_data("sk-1234567890abcdef1234567890"))
        self.assertFalse(contains_sensitive_memory_data("My exam deadline is Friday at 10am"))

        seen_task_types = []

        class FakeRouter:
            def chat(self, messages, task_type="standard", **kwargs):
                seen_task_types.append(task_type)
                payload = [
                    {"category": "deadline", "key": "OS exam", "value": "Friday at 10am"},
                    {"category": "secret", "key": "api key", "value": "sk-99999999999999999999"},
                    {"category": "preference", "key": "coffee", "value": "black iced coffee"},
                ]
                return RoutedResponse(content=json.dumps(payload), provider="gemini", model="gemini-2.5-flash", tier="standard")

        with patch("Brain.router.get_model_router", return_value=FakeRouter()):
            added = self.store.extract_candidate_facts(
                "Remember my OS exam is Friday at 10am and I love black iced coffee.",
                "Noted!",
            )

        self.assertEqual(seen_task_types, ["memory_extract"])
        # Sensitive api key candidate must be filtered out
        self.assertEqual(len(added), 2)

        # Pending items must NOT enter approved context yet
        self.assertEqual(self.store.get_approved_context("exam"), "")

        # Keep #1 -> enters FTS5 approved context; Forget #2 -> rejected
        ok1, _ = self.store.keep_memory(added[0]["id"])
        self.assertTrue(ok1)
        ok2, _ = self.store.forget_memory(added[1]["id"])
        self.assertTrue(ok2)

        ctx = self.store.get_approved_context("OS exam")
        self.assertIn("Friday at 10am", ctx)
        self.assertNotIn("black iced coffee", ctx)

    def test_02_conversation_fts_search_and_yesterday(self):
        yday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d 14:30:00")
        today = datetime.now().strftime("%Y-%m-%d 09:00:00")
        self.store.log_conversation("how do I tune neural networks", "Start with learning rate.", created_at=yday)
        self.store.log_conversation("open notepad", "Opened notepad.", created_at=today)

        res_y = self.store.search_conversations(query="", when="yesterday")
        self.assertIn("neural networks", res_y)
        self.assertNotIn("notepad", res_y)

        res_topic = self.store.search_conversations(query="neural")
        self.assertIn("learning rate", res_topic.lower())

    def test_03_clipboard_history_secret_filter_and_cap_500(self):
        self.assertFalse(self.store.record_clipboard_text("password=letmein123"))
        self.assertFalse(self.store.record_clipboard_text("ghp_1234567890abcdefghij1234567890"))
        self.assertTrue(self.store.record_clipboard_text("docker compose up --build"))
        # Duplicate consecutive copy ignored
        self.assertFalse(self.store.record_clipboard_text("docker compose up --build"))

        for i in range(510):
            self.store.record_clipboard_text(f"snippet line {i}")

        row = self.store._conn.execute("SELECT COUNT(*) AS n FROM clipboard_history").fetchone()
        self.assertEqual(row["n"], 500)

        found = self.store.search_clipboard("snippet line 509")
        self.assertIn("snippet line 509", found)
        # Earliest snippet 0 was evicted past cap
        self.assertNotIn("snippet line 0\n", found)

    def test_04_personas_and_router_commands(self):
        personas = self.store.list_personas()
        self.assertIn("study_buddy", personas)
        self.assertIn("formal", personas)
        self.assertIn("short_answers", personas)

        cid = self.store.add_memory_candidate("project", "hackathon", "Buddha voice agent")
        self.store.log_conversation("let us plan hackathon architecture", "Sounds good!", created_at=(datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d 11:00:00"))
        self.store.record_clipboard_text("kubectl get pods -n buddha")

        with patch.object(ms_mod, "get_memory_store", return_value=self.store), \
             patch("Brain.intent_router.speak_async"), \
             patch("Brain.intent_router.show_results_in_popup"):
            router = IntentRouter()

            r_new = router.process("show new memories")
            self.assertIn("Buddha voice agent", r_new["response"])

            r_keep = router.process(f"keep {cid}")
            self.assertEqual(r_keep["status"], "success")
            self.assertIn("Buddha voice agent", self.store.get_approved_context("hackathon"))

            r_talk = router.process("what did we talk about yesterday")
            self.assertIn("hackathon architecture", r_talk["response"])

            r_clip = router.process("what did i copy about kubectl")
            self.assertIn("kubectl get pods", r_clip["response"])

            r_persona = router.process("switch to study buddy")
            self.assertEqual(r_persona["status"], "success")
            self.assertEqual(self.store.get_active_persona(), "study_buddy")
            self.assertIn("step-by-step", self.store.get_active_persona_prompt().lower())

            r_short = router.process("short answers")
            self.assertEqual(self.store.get_active_persona(), "short_answers")


if __name__ == "__main__":
    unittest.main()

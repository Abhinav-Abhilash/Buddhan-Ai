"""Unit & integration tests for Stage 4 — Scheduler, Briefing, Routines, Overnight Agent."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import Brain.outbox as ob_mod
import Brain.scheduler as sched_mod
from Brain.guards import get_loop_guard
from Brain.intent_router import IntentRouter
from Brain.policy import get_approval_manager, get_policy_state
from Brain.routines import RoutinesManager
from Brain.scheduler import ProactiveScheduler


class Stage4ProactiveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "sched_test.db")
        self.notices = []
        self.sched = ProactiveScheduler(db_path=self.db_path, notify_cb=self.notices.append)
        get_policy_state().clear_all()
        get_approval_manager().reset()
        get_loop_guard().clear()

    def tearDown(self):
        self.sched.close()
        self._tmp.cleanup()

    def test_01_once_interval_cron_parsing_and_due_execution(self):
        base = datetime(2026, 12, 8, 10, 0, 0)  # Tuesday
        r1 = self.sched.parse_and_schedule("remind me at 6 pm to submit report", now=base)
        self.assertEqual(r1["status"], "success")
        r2 = self.sched.parse_and_schedule("every 30 minutes drink water", now=base)
        self.assertEqual(r2["status"], "success")
        r3 = self.sched.parse_and_schedule("every Monday at 9 am weekly sync", now=base)
        self.assertEqual(r3["status"], "success")

        jobs = self.sched.list_jobs()
        self.assertEqual(len(jobs), 3)

        # Advance past 30m and 6pm -> interval & once fire; weekly stays pending
        fired = self.sched.run_due_jobs(now=datetime(2026, 12, 8, 18, 5, 0))
        self.assertIn("submit report", fired)
        self.assertIn("drink water", fired)
        self.assertNotIn("weekly sync", fired)

        self.assertTrue(self.sched.cancel_job(r3["id"]))
        self.assertEqual(len(self.sched.list_jobs()), 1)  # only interval remains enabled

    def test_02_overnight_catchup_and_never_twice_in_one_day(self):
        outbox = ob_mod.ApprovalOutbox(db_path=self.db_path)
        try:
            fake_gws = MagicMock()
            fake_gws.gmail_list_unread.return_value = {
                "status": "success",
                "data": [{"from": "Prof <prof@uni.edu>", "subject": "Project Deadline", "snippet": "Please confirm Friday."}],
            }
            fake_gws.calendar_get_today.return_value = {"status": "success", "data": [{"title": "Algo Lab"}]}

            fake_mr = MagicMock()
            fake_mr.chat.return_value = MagicMock(content="Hi Prof, confirmed for Friday. Best, Abhinav", error=None)

            # PC was off at 5am, turns on at 09:15 -> runs once on startup!
            morning = datetime(2026, 12, 8, 9, 15, 0)
            with patch("Brain.google_workspace_client.get_google_client", return_value=fake_gws), \
                 patch.object(ob_mod, "get_outbox", return_value=outbox), \
                 patch("Brain.router.get_model_router", return_value=fake_mr):
                ov1 = self.sched.run_overnight_agent(now=morning)
                ov2 = self.sched.run_overnight_agent(now=morning + timedelta(hours=1))

            self.assertEqual(ov1["status"], "success")
            self.assertEqual(ov1["drafts_count"], 1)
            # Never runs twice in one day
            self.assertEqual(ov2["status"], "skipped")
            self.assertEqual(ov2["reason"], "already_ran_today")

            # Draft is queued in Outbox as pending, NEVER sent
            pending = outbox.list_items("pending")
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["kind"], "email_draft")
            fake_gws.gmail_send.assert_not_called()
            fake_gws.send_draft.assert_not_called()
        finally:
            outbox.close()

    def test_03_morning_briefing_and_yaml_routines(self):
        fake_gws = MagicMock()
        fake_gws.gmail_list_unread.return_value = {
            "status": "success",
            "data": [{"from": "Alice <alice@example.com>", "subject": "Hello"}],
        }
        fake_gws.calendar_get_today.return_value = {"status": "success", "data": [{"title": "Standup"}]}
        outbox = ob_mod.ApprovalOutbox(db_path=self.db_path)
        try:
            self.sched.add_once("Pay fees", datetime(2026, 12, 8, 17, 0, 0))
            with patch("Tools.weather.get_weather_by_address", return_value="Kochi: 30C Clear"), \
                 patch("Brain.google_workspace_client.get_google_client", return_value=fake_gws), \
                 patch.object(ob_mod, "get_outbox", return_value=outbox), \
                 patch.object(sched_mod, "get_scheduler", return_value=self.sched), \
                 patch("Brain.intent_router.speak_async"), \
                 patch("Brain.intent_router.show_results_in_popup"):
                router = IntentRouter()
                res = router.process("brief me")
                self.assertEqual(res["status"], "success")
                txt = res["response"]
                self.assertIn("Kochi: 30C Clear", txt)
                self.assertIn("Standup", txt)
                self.assertIn("Alice", txt)
                self.assertIn("Pay fees", txt)

                rem_list = router.process("list reminders")
                self.assertEqual(rem_list["status"], "success")
                self.assertIn("Pay fees", rem_list["response"])

                rem_cancel = router.process("cancel reminder 1")
                self.assertEqual(rem_cancel["status"], "success")

                # Test YAML routines through normal tool path
                rmgr = RoutinesManager()
                self.assertTrue(rmgr.has_routine("good night"))
                self.assertTrue(rmgr.has_routine("study mode"))
                with patch.object(router.registry, "execute", return_value="OK") as ex:
                    r_res = rmgr.run("good night", router=router)
                self.assertEqual(r_res["status"], "success")
                self.assertEqual(ex.call_count, 3)
        finally:
            outbox.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

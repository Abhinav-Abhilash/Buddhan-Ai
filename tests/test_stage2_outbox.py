"""Unit & integration tests for Stage 2 — Persistent Approval Outbox."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import Brain.outbox as ob_mod
from Brain.email_flow import EmailDraftFlow
from Brain.guards import get_loop_guard
from Brain.intent_engine import IntentResult
from Brain.intent_router import IntentRouter
from Brain.policy import get_approval_manager, get_policy_state


class Stage2OutboxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "outbox_test.db")
        self.outbox = ob_mod.ApprovalOutbox(db_path=self.db_path)
        get_policy_state().clear_all()
        get_approval_manager().reset()
        get_loop_guard().clear()

    def tearDown(self):
        self.outbox.close()
        self._tmp.cleanup()

    def test_01_enqueue_list_edit_reject_approve(self):
        id1 = self.outbox.enqueue("whatsapp_send", "send_whatsapp", "Mom", {"contact": "Mom", "message": "Hi"}, preview="Hi")
        id2 = self.outbox.enqueue("gmail_send", "gmail_send", "boss@example.com", {"to": "boss@example.com", "subject": "Update", "body": "Old"}, subject="Update")

        listing = self.outbox.format_outbox()
        self.assertIn(f"#{id1}", listing)
        self.assertIn(f"#{id2}", listing)
        self.assertIn("2 pending", listing)

        ed = self.outbox.edit_item(id2, "New updated email body")
        self.assertEqual(ed["status"], "success")
        self.assertEqual(self.outbox.get_item(id2)["payload"]["body"], "New updated email body")

        rej = self.outbox.reject(id1)
        self.assertEqual(rej["status"], "success")
        self.assertEqual(self.outbox.get_item(id1)["status"], "rejected")

        app = self.outbox.approve(id2, executor=lambda it: f"SENT:{it['payload']['body']}")
        self.assertEqual(app["status"], "success")
        self.assertIn("New updated email body", app["result"])
        self.assertEqual(self.outbox.get_item(id2)["status"], "done")

    def test_02_approve_all_reads_count_and_confirms(self):
        self.outbox.enqueue("whatsapp_send", "send_whatsapp", "A", {"message": "1"})
        self.outbox.enqueue("whatsapp_send", "send_whatsapp", "B", {"message": "2"})
        req = self.outbox.request_approve_all()
        self.assertEqual(req["status"], "confirmation_required")
        self.assertEqual(req["count"], 2)
        self.assertIn("2 pending", req["response"])

        # Non-exact cancel leaves pending
        cancel = self.outbox.handle_followup("no")
        self.assertEqual(cancel["status"], "cancelled")
        self.assertEqual(len(self.outbox.list_items("pending")), 2)

        # Confirm executes all
        self.outbox.request_approve_all()
        done = self.outbox.handle_followup("yes, approve all", executor=lambda it: "OK")
        self.assertEqual(done["status"], "success")
        self.assertEqual(done["approved_count"], 2)
        self.assertEqual(len(self.outbox.list_items("pending")), 0)

    def test_03_router_commands_and_email_flow_integration(self):
        mock_client = MagicMock()
        mock_client.create_draft.return_value = {"status": "success", "data": {"draftId": "dr_outbox_99"}}
        with patch.object(ob_mod, "get_outbox", return_value=self.outbox), \
             patch("Brain.email_flow.get_google_client", return_value=mock_client), \
             patch("Brain.email_flow.cloud_generate_text", return_value="Hello,\n\nDraft text.\n\nAbhinav"), \
             patch("Brain.intent_router.speak_async"), \
             patch("Brain.intent_router.show_results_in_popup"):

            # Email draft automatically registers in Outbox
            flow = EmailDraftFlow()
            flow._interactive_dialogs = False
            flow.handle_turn("write an email")
            flow.handle_turn("alex@example.com")
            flow.handle_turn("Demo")
            flow.handle_turn("Meeting at 5pm")
            flow.handle_turn("short")
            flow.handle_turn("no")
            flow.handle_turn("yes")

            pending = self.outbox.list_items("pending")
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["target"], "alex@example.com")

            # Router 'show outbox' + 'gmail_send' interception
            router = IntentRouter()
            q_res = router._handle_action(
                IntentResult("GOOGLE_GMAIL", 1.0, "gmail_send", {"to": "x@y.com", "subject": "Hi", "body": "Test"}, None, "t"),
                "send email to x@y.com",
            )
            self.assertEqual(q_res["status"], "queued_outbox")
            self.assertEqual(len(self.outbox.list_items("pending")), 2)

            show = router.process("show outbox")
            self.assertEqual(show["status"], "success")
            self.assertIn("Outbox (2 pending)", show["response"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

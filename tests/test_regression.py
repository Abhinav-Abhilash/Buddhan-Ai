"""
Core regression test suite for Buddhan-Ai.

Verifies after every stage that:
1. Weather command still routes & responds cleanly
2. Play music command still routes & resolves saved favorites cleanly
3. Check email command still routes cleanly
4. WhatsApp command still parses & dispatches cleanly
5. "hey buddha stop" still triggers SpeechBuffer.force_stop()
6. Conversational email-drafting flow works end-to-end (draft only + exact confirmation)
7. Stage 0 housekeeping invariants hold
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Brain.email_flow import EmailDraftFlow, EmailFlowStep
from Brain.intent_engine import IntentResult
from Brain.intent_router import IntentRouter
from SpeechToText.speech_buffer import BufferState, SpeechBuffer


class CoreRegressionTests(unittest.TestCase):
    def setUp(self):
        from Brain.guards import get_loop_guard
        from Brain.policy import get_approval_manager, get_policy_state
        get_policy_state().clear_all()
        get_approval_manager().reset()
        get_loop_guard().clear()

    def test_01_weather_routes_and_speaks(self):
        router = IntentRouter()
        fake = IntentResult(
            intent="QUERY_WEATHER",
            confidence=0.98,
            tool="get_weather",
            params={"location": "Kochi"},
            response=None,
            raw_output="test",
        )
        with patch.object(router.engine, "classify", return_value=fake), \
             patch.object(router.registry, "execute", return_value="29C, Partly Cloudy"), \
             patch.object(router.engine, "generate_tool_response", return_value="It is 29 degrees and partly cloudy in Kochi."), \
             patch("Brain.intent_router.speak_async"):
            res = router.process("what is the weather")
        self.assertEqual(res.get("status"), "success")
        self.assertEqual(res.get("tool"), "get_weather")
        self.assertIn("29", res.get("response", ""))

    def test_02_play_music_routes_without_llm_regression(self):
        router = IntentRouter()
        with patch("Tools.Simple_Automations.music_player.BackgroundMusicPlayer.play", return_value="Playing 'Rehbara'."), \
             patch("Brain.intent_router.speak_async"):
            res = router.process("play my favorite song")
        self.assertEqual(res.get("status"), "success")
        self.assertEqual(res.get("tool"), "play_music_spotify")
        self.assertIn("Playing", res.get("result", ""))

    def test_03_check_email_routes_cleanly(self):
        router = IntentRouter()
        fake = IntentResult(
            intent="GOOGLE_GMAIL",
            confidence=0.96,
            tool="gmail_check_unread",
            params={"limit": 3},
            response=None,
            raw_output="test",
        )
        sample_unread = json.dumps([
            {"subject": "Standup", "from": "Team <team@example.com>", "date": "2026-12-08"}
        ])
        with patch.object(router.engine, "classify", return_value=fake), \
             patch.object(router.registry, "execute", return_value=sample_unread), \
             patch("Brain.intent_router.speak_async"), \
             patch("Brain.intent_router.show_results_in_popup"):
            res = router.process("check my email")
        self.assertEqual(res.get("status"), "success")
        self.assertEqual(res.get("tool"), "gmail_check_unread")
        self.assertIsInstance(res.get("data"), (list, dict))

    def test_04_whatsapp_fast_path_dispatches(self):
        router = IntentRouter()
        fake_wa = MagicMock()
        fake_wa.AGENT_NAME = "WhatsApp Agent"
        fake_wa.process.return_value = {"success": True, "response": "Drafted WhatsApp message for Mom."}
        with patch("Agents.WhatsApp_Agent.agent.get_whatsapp_agent", return_value=fake_wa), \
             patch("Brain.intent_router.speak_async"):
            req = router.process("whatsapp mom saying on my way")
            if req.get("status") == "approval_required":
                res = router.process("yes")
            elif req.get("status") == "queued_outbox":
                oid = req.get("outbox_id")
                res = router.process(f"approve {oid}")
            else:
                res = req
        self.assertEqual(res.get("status"), "success")
        fake_wa.process.assert_called_once()

    def test_05_hey_buddha_stop_forces_reset(self):
        buf = SpeechBuffer()
        buf.start_immediate_execution("tell me a long story")
        self.assertEqual(buf.state, BufferState.EXECUTING)
        self.assertTrue(buf.is_stop_command("hey buddha stop"))
        self.assertFalse(buf.is_stop_command("hey buddha please tell me today's date"))
        with patch("shared_state.request_tts_stop") as mock_tts_stop:
            buf.force_stop()
        mock_tts_stop.assert_called_once()
        self.assertEqual(buf.state, BufferState.LISTENING)
        self.assertTrue(buf.is_cancelled())

    def test_06_email_drafting_flow_preserved(self):
        self.assertTrue(EmailDraftFlow.matches_trigger("write an email"))
        self.assertFalse(EmailDraftFlow.matches_trigger("check my email"))
        mock_client = MagicMock()
        mock_client.create_draft.return_value = {"status": "success", "data": {"draftId": "d_reg_1"}}
        mock_client.delete_draft.return_value = {"status": "success", "data": {"deleted": True}}
        with patch("Brain.email_flow.get_google_client", return_value=mock_client), \
             patch("Brain.email_flow.cloud_generate_text", return_value="Hello,\n\nStatus is green.\n\nRegards,\nAbhinav"):
            flow = EmailDraftFlow()
            flow._interactive_dialogs = False
            flow.handle_turn("draft an email")
            flow.handle_turn("test@example.com")
            flow.handle_turn("Weekly status")
            flow.handle_turn("All milestones on track")
            flow.handle_turn("short")
            flow.handle_turn("no")
            res = flow.handle_turn("yes")
            self.assertEqual(flow.step, EmailFlowStep.REVIEWING)
            self.assertTrue(res.get("draft_saved"))
            mock_client.create_draft.assert_called_once()
            flow.handle_turn("send")
            self.assertEqual(flow.step, EmailFlowStep.CONFIRMING_SEND)
            flow.handle_turn("yes please")  # non-exact confirmation keeps draft
            self.assertEqual(flow.step, EmailFlowStep.REVIEWING)
            flow.handle_turn("discard")
            self.assertEqual(flow.step, EmailFlowStep.IDLE)
            mock_client.delete_draft.assert_called_once_with("d_reg_1")

    def test_07_stage0_housekeeping_and_ui_shims(self):
        lic = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2026 AntiGravity Contributors", lic)
        self.assertIn("Copyright (c) 2026 Abhinav Abhilash (@Abhinav-Abhilash)", lic)
        notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("pranithvelar/Jarvis", notices)
        self.assertIn("ankitjha67/JARVIS", notices)
        self.assertIn("open-jarvis/OpenJarvis", notices)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Credits", readme)
        self.assertNotIn("main_trial.py", readme)
        for removed in ("co.brain.py", "github file  open_cv.txt", "explain.drawio", "make_req.py", "main_trial.py"):
            self.assertFalse((ROOT / removed).exists(), f"{removed} still exists")
        self.assertTrue((ROOT / "input.txt").exists())
        self.assertTrue((ROOT / "image.png").exists())

        import UI.buddha_ui as buddha_ui
        import UI.jarvis_ui as jarvis_shim
        import shared_state
        self.assertIs(jarvis_shim.JarvisWindow, buddha_ui.BuddhaWindow)
        self.assertIs(jarvis_shim.start_jarvis_ui, buddha_ui.start_buddha_ui)
        self.assertIsNotNone(shared_state.set_buddha_state)


if __name__ == "__main__":
    unittest.main(verbosity=2)

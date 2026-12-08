"""Unit tests for Buddha Co-Founder Spoken Style, Narration, Outbox Confirm, TTS & UI Orb."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import Brain.outbox as ob_mod
import shared_state
from Brain.guards import get_loop_guard
from Brain.intent_router import IntentRouter
from Brain.memory_store import FTSMemoryStore
from Brain.policy import get_approval_manager, get_policy_state
from TextToSpeech import Fast_DF_TTS as tts_mod
from buddha_config import ORB_STATE_COLORS, get_orb_color


class CofounderStyleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_outbox = os.path.join(self.tmp.name, "outbox.db")
        self.db_mem = os.path.join(self.tmp.name, "mem.db")
        self.outbox = ob_mod.ApprovalOutbox(db_path=self.db_outbox)
        self.mstore = FTSMemoryStore(db_path=self.db_mem)
        get_policy_state().clear_all()
        get_approval_manager().reset()
        get_loop_guard().clear()

    def tearDown(self):
        self.outbox.close()
        self.mstore.close()
        self.tmp.cleanup()

    def test_01_cofounder_default_persona(self):
        self.assertIn("cofounder", self.mstore.list_personas())
        self.assertEqual(self.mstore.get_active_persona(), "cofounder")
        prompt = self.mstore.get_active_persona_prompt()
        self.assertIn("one short sentence", prompt.lower())
        self.assertIn("never use filler", prompt.lower())

    def test_02_whatsapp_fast_path_dry_run_narration_order(self):
        import typed_cli

        with patch("Brain.intent_router.speak_async"):
            res = typed_cli.run_typed_command("dry run send a WhatsApp to Rahul saying hi", no_tts=True)

        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["tool"], "send_whatsapp")
        expected = [
            "Opening WhatsApp.",
            "Finding the chat with Rahul.",
            "Typing the message.",
            "Sent.",
        ]
        self.assertEqual(res.get("lines"), expected)
        # Check ordering in rendered response text too
        text = res["response"]
        positions = [text.index(line) for line in expected]
        self.assertEqual(positions, sorted(positions))

    def test_03_irreversible_outbox_confirm_and_honest_failure(self):
        router = IntentRouter()
        with patch.object(ob_mod, "get_outbox", return_value=self.outbox), \
             patch("Brain.intent_router.speak_async"):
            # Step 1: Queue WhatsApp -> asks once with why irreversible
            q = router.process("send a WhatsApp to Rahul saying hi")
            self.assertEqual(q["status"], "queued_outbox")
            self.assertIn("That can't be unsent once it's read. Shall I send it?", q["response"])

            # Step 2: Confirm "yes" -> executes -> "Done."
            with patch.object(self.outbox, "_default_execute", return_value="Sent."):
                done = router.process("yes")
            self.assertEqual(done["status"], "success")
            self.assertEqual(done["response"], "Done.")

            # Step 3: Decline "no" cancels cleanly
            router.process("send a WhatsApp to Rahul saying hey again")
            cancelled = router.process("no")
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertEqual(cancelled["response"], "Cancelled.")

            # Step 4: Honest failure line without apology when WhatsApp isn't open
            router.process("send a WhatsApp to Rahul saying test fail")
            with patch.object(self.outbox, "_default_execute", side_effect=RuntimeError("WhatsApp isn't open.")):
                fail_res = router.process("yes")
            self.assertEqual(fail_res["status"], "error")
            self.assertEqual(fail_res["response"], "That didn't send. WhatsApp isn't open.")
            self.assertNotIn("sorry", fail_res["response"].lower())

    def test_04_tts_env_config_streaming_and_voice_test(self):
        with patch.dict(os.environ, {"BUDDHA_TTS_VOICE": "en-US-GuyNeural", "BUDDHA_TTS_RATE": "+5%", "BUDDHA_TTS_PITCH": "-2Hz"}):
            self.assertEqual(tts_mod.get_tts_voice(), "en-US-GuyNeural")
            self.assertEqual(tts_mod.get_tts_rate(), "+5%")
            self.assertEqual(tts_mod.get_tts_pitch(), "-2Hz")

        # voice test covers all 4 requested Edge voices + current voice
        spoken = []
        with patch.dict(os.environ, {"BUDDHA_TTS_VOICE": "Rasalgethi"}):
            vt = tts_mod.run_voice_test(speak_fn=lambda txt, v: spoken.append((v, txt)))
        voices_tested = [v for v, _ in spoken]
        for expected_v in (
            "en-GB-RyanNeural",
            "en-GB-ThomasNeural",
            "en-US-GuyNeural",
            "en-IN-PrabhatNeural",
            "Rasalgethi",
        ):
            self.assertIn(expected_v, voices_tested)
        self.assertEqual(vt["status"], "success")

        # Streaming sentence split + ordered narration pause
        sents = tts_mod.split_sentences("First sentence. Second sentence! Third?")
        self.assertEqual(sents, ["First sentence.", "Second sentence!", "Third?"])

        played_order = []
        with patch.object(tts_mod, "_synth_sentence_file", side_effect=lambda s, *a: f"/tmp/{len(played_order)}_{s}"), \
             patch.object(tts_mod, "_play_interruptible", side_effect=lambda p: played_order.append(p)), \
             patch("TextToSpeech.Fast_DF_TTS._time.sleep"), \
             patch("os.path.exists", return_value=True), \
             patch("os.remove"):
            tts_mod.speak("Opening WhatsApp. Sent.")
        self.assertEqual(len(played_order), 2)
        self.assertIn("Opening WhatsApp.", played_order[0])
        self.assertIn("Sent.", played_order[1])

    def test_05_ui_orb_single_config_dict_and_shared_state_sync(self):
        self.assertEqual(
            set(ORB_STATE_COLORS.keys()),
            {"idle", "listening", "working", "speaking", "error"},
        )
        self.assertEqual(get_orb_color("idle"), ORB_STATE_COLORS["idle"])
        self.assertEqual(get_orb_color("listening"), ORB_STATE_COLORS["listening"])
        self.assertEqual(get_orb_color("working"), ORB_STATE_COLORS["working"])
        self.assertEqual(get_orb_color("processing"), ORB_STATE_COLORS["working"])
        self.assertEqual(get_orb_color("speaking"), ORB_STATE_COLORS["speaking"])
        self.assertEqual(get_orb_color("error"), ORB_STATE_COLORS["error"])

        seen_states = []
        with patch("UI.buddha_ui.set_state", side_effect=lambda st: seen_states.append(("main", st))), \
             patch("UI.voice_popup.set_popup_orb_state", side_effect=lambda st: seen_states.append(("popup", st))):
            shared_state.set_listening(True)
            self.assertEqual(shared_state.get_buddha_state(), "listening")
            shared_state.set_speaking(True)
            self.assertEqual(shared_state.get_buddha_state(), "speaking")
            shared_state.set_speaking(False)
            self.assertEqual(shared_state.get_buddha_state(), "listening")
            shared_state.set_listening(False)
            self.assertEqual(shared_state.get_buddha_state(), "idle")
            shared_state.set_error_state(True)
            self.assertEqual(shared_state.get_buddha_state(), "error")
            shared_state.set_error_state(False)
            self.assertEqual(shared_state.get_buddha_state(), "idle")

    def test_06_gemini_replaces_claude_app_or_chrome(self):
        from Brain.fast_path import try_fast_path
        from Brain.tools_registry import ToolsRegistry

        fp = try_fast_path("open gemini")
        self.assertIsNotNone(fp)
        self.assertEqual(fp["result"].tool, "find_gemini")

        reg = ToolsRegistry()
        # Case 1: No Gemini app -> opens Chrome to https://gemini.google.com/app
        with patch.object(reg, "_find_gemini_app_shortcut", return_value=None), \
             patch.object(reg, "_find_chrome_executable", return_value=r"C:\Program Files\Google\Chrome\Application\chrome.exe"), \
             patch("subprocess.Popen") as mock_popen, \
             patch("pyperclip.copy"), \
             patch("pyautogui.hotkey"), \
             patch("time.sleep"), \
             patch("TextToSpeech.Fast_DF_TTS.speak"):
            res_web = reg.execute("find_claude", {"original_query": "quantum error correction"})
        self.assertEqual(res_web["mode"], "chrome_gemini")
        mock_popen.assert_called_once()
        launched_args = mock_popen.call_args[0][0]
        self.assertIn("chrome.exe", launched_args[0].lower())
        self.assertEqual(launched_args[1], "https://gemini.google.com/app")

        # Case 2: Gemini app shortcut exists -> opens app directly (not Chrome)
        with patch.object(reg, "_find_gemini_app_shortcut", return_value=r"C:\Fake\Google Gemini.lnk"), \
             patch("os.startfile", create=True) as mock_start, \
             patch("pyperclip.copy"), \
             patch("pyautogui.hotkey"), \
             patch("time.sleep"), \
             patch("TextToSpeech.Fast_DF_TTS.speak"):
            res_app = reg.execute("find_gemini", {"original_query": "roadmap"})
        self.assertEqual(res_app["mode"], "gemini_app")
        mock_start.assert_called_once_with(r"C:\Fake\Google Gemini.lnk")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for Stage 8: Two-stage wake gate, local MFCC voiceprint, and barge-in."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import speech_recognition as sr

import SpeechToText.voiceprint as vp_mod
from Brain.intent_router import IntentRouter
from SpeechToText.voiceprint import (
    VoiceprintManager,
    is_barge_in_enabled,
    passes_acoustic_wake_gate,
    should_trigger_barge_in,
)
from SpeechToText.wake_word_detector import WakeWordDetector


def _synth_voice(freqs=(160.0, 520.0, 1450.0), amp=6000.0, duration=0.8, sr_hz=16000) -> bytes:
    t = np.linspace(0.0, duration, int(sr_hz * duration), endpoint=False)
    sig = np.zeros_like(t)
    for idx, f in enumerate(freqs):
        sig += (amp / (idx + 1.0)) * np.sin(2.0 * np.pi * f * t)
    # Slight amplitude envelope like speech
    sig *= 0.6 + 0.4 * np.sin(2.0 * np.pi * 4.0 * t)
    return np.clip(sig, -32767, 32767).astype("<i2").tobytes()


class Stage8VoiceTests(unittest.TestCase):
    def test_01_two_stage_wake_gate_rejects_silence_before_asr(self):
        quiet = (np.ones(int(16000 * 0.5), dtype="<i2") * 20).tobytes()
        ok_q, reason_q = passes_acoustic_wake_gate(quiet, sample_rate=16000)
        self.assertFalse(ok_q)
        self.assertIn("low_energy", reason_q)

        voiced = _synth_voice()
        ok_v, _ = passes_acoustic_wake_gate(voiced, sample_rate=16000)
        self.assertTrue(ok_v)

        rec = MagicMock(spec=sr.Recognizer)
        detector = WakeWordDetector(rec)

        # Quiet audio MUST skip recognize_google completely
        quiet_audio = sr.AudioData(quiet, 16000, 2)
        self.assertIsNone(detector.process_captured_audio(quiet_audio))
        rec.recognize_google.assert_not_called()

        # Voiced audio proceeds to ASR confirmation
        rec.recognize_google.return_value = "hey buddha what time is it"
        voiced_audio = sr.AudioData(voiced, 16000, 2)
        with patch("SpeechToText.wake_word_detector.show_voice_popup"), \
             patch("SpeechToText.wake_word_detector.update_voice_text"), \
             patch("SpeechToText.wake_word_detector.set_voice_popup_status"), \
             patch("SpeechToText.wake_word_detector._duck_on_wake"):
            cmd = detector.process_captured_audio(voiced_audio)
        self.assertEqual(cmd, "what time is it")
        rec.recognize_google.assert_called_once()

    def test_02_local_mfcc_voiceprint_enroll_and_verify(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            npz_path = Path(tmpdir) / "voiceprint.npz"
            vp = VoiceprintManager(npz_path=npz_path)
            self.assertFalse(vp.is_enrolled())

            speaker_a_samples = [_synth_voice((150.0 + i * 2, 500.0, 1400.0)) for i in range(5)]
            ok, msg = vp.enroll_from_samples(speaker_a_samples, sample_rate=16000)
            self.assertTrue(ok, msg)
            self.assertTrue(npz_path.exists())
            self.assertTrue(vp.is_enrolled())

            same_speaker = _synth_voice((155.0, 505.0, 1410.0))
            ok_same, score_same = vp.verify_audio(same_speaker, sample_rate=16000, threshold=0.80)
            self.assertTrue(ok_same, f"Same speaker score too low: {score_same}")

            other_speaker = _synth_voice((420.0, 1900.0, 3900.0))
            _, score_other = vp.verify_audio(other_speaker, sample_rate=16000, threshold=0.80)
            self.assertGreater(score_same, score_other)

    def test_03_barge_in_default_off_and_threshold(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BUDDHA_BARGE_IN", None)
            self.assertFalse(is_barge_in_enabled())
        with patch.dict(os.environ, {"BUDDHA_BARGE_IN": "1"}):
            self.assertTrue(is_barge_in_enabled())

        loud_speech = _synth_voice(amp=5000.0, duration=0.3)
        quiet = (np.ones(1600, dtype="<i2") * 30).tobytes()
        self.assertTrue(should_trigger_barge_in(loud_speech))
        self.assertFalse(should_trigger_barge_in(quiet))

    def test_04_router_voiceprint_commands(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vp = VoiceprintManager(npz_path=Path(tmpdir) / "vp.npz")
            with patch.object(vp_mod, "get_voiceprint_manager", return_value=vp), \
                 patch.object(vp, "enroll_interactive", return_value=(True, "Enrolled 5 samples.")), \
                 patch("Brain.intent_router.speak_async"):
                router = IntentRouter()
                r_status = router.process("voiceprint status")
                self.assertIn("enrolled=False", r_status["response"])

                r_enroll = router.process("enroll my voice")
                self.assertEqual(r_enroll["status"], "success")
                self.assertIn("Enrolled 5 samples", r_enroll["response"])


if __name__ == "__main__":
    unittest.main()

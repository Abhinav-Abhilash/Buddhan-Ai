"""
Fast Text-to-Speech using Edge TTS with async generation
Optimized for minimal latency - no subprocess overhead
Integrated with Adaptive Volume Control for BUDDHA
Supports mid-speech interruption via pygame mixer.
"""
import os
import sys
import asyncio
import base64
import re
import tempfile
import threading
import time as _time
import wave
from typing import Any, Callable, Dict, List, Optional, Sequence
import edge_tts
import requests
from dotenv import load_dotenv

load_dotenv()

try:
    from playsound import playsound
    _PLAYSOUND_AVAILABLE = True
except ImportError:
    _PLAYSOUND_AVAILABLE = False

# pygame mixer for interruptible playback
try:
    import pygame
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    _PYGAME_AVAILABLE = True
except Exception:
    _PYGAME_AVAILABLE = False

# Add parent directory for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared_state import set_speaking, is_tts_stop_requested, clear_tts_stop

# Thread lock to prevent multiple audio playing at once
_speak_lock = threading.Lock()

# Reuse event loop for better performance
_loop = None

# Adaptive volume control - lazy loaded
_adaptive_volume = None


def _get_adaptive_volume():
    """Lazy-load adaptive volume controller to avoid circular imports."""
    global _adaptive_volume
    if _adaptive_volume is None:
        try:
            from Laptop_Controls.adaptive_volume import get_adaptive_volume
            _adaptive_volume = get_adaptive_volume()
            print("[TTS] Adaptive volume control loaded")
        except Exception as e:
            print(f"[TTS] Adaptive volume unavailable: {e}")
    return _adaptive_volume


def _get_loop():
    """Get or create event loop"""
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
    return _loop


async def _generate_audio(text: str, output_file: str, voice: str, rate: str = "+0%", pitch: str = "+0Hz") -> bool:
    """Generate audio file using Edge TTS async API directly."""
    try:
        communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
        await communicate.save(output_file)
        return True
    except Exception as e:
        print(f"[TTS] Generation error: {e}")
        return False


def _play_interruptible(filepath: str):
    """
    Play an audio file with support for mid-play interruption.

    Uses pygame.mixer (preferred) which supports .stop().
    Falls back to playsound if pygame is unavailable.
    Checks is_tts_stop_requested() every 50 ms during playback.
    """
    if _PYGAME_AVAILABLE:
        try:
            pygame.mixer.music.load(filepath)
            pygame.mixer.music.play()

            while pygame.mixer.music.get_busy():
                if is_tts_stop_requested():
                    pygame.mixer.music.stop()
                    clear_tts_stop()
                    print("[TTS] Audio stopped (interrupt)")
                    return
                _time.sleep(0.05)
            return
        except Exception as e:
            print(f"[TTS] pygame play error: {e}, falling back to playsound")

    # Fallback: playsound (blocking, not interruptible)
    if _PLAYSOUND_AVAILABLE:
        playsound(filepath)
    else:
        print("[TTS] No audio backend available")


DEFAULT_GEMINI_VOICE = "Rasalgethi"
DEFAULT_EDGE_FALLBACK_VOICE = "en-GB-RyanNeural"
CANDIDATE_EDGE_VOICES = [
    "en-GB-RyanNeural",
    "en-GB-ThomasNeural",
    "en-US-GuyNeural",
    "en-IN-PrabhatNeural",
]


def get_tts_voice() -> str:
    val = (os.getenv("BUDDHA_TTS_VOICE") or DEFAULT_GEMINI_VOICE).strip()
    return val or DEFAULT_GEMINI_VOICE


def get_tts_rate() -> str:
    val = (os.getenv("BUDDHA_TTS_RATE") or "+0%").strip()
    return val or "+0%"


def get_tts_pitch() -> str:
    val = (os.getenv("BUDDHA_TTS_PITCH") or "+0Hz").strip()
    return val or "+0Hz"


def get_narration_pause() -> float:
    try:
        return max(0.05, min(2.0, float(os.getenv("BUDDHA_TTS_NARRATION_PAUSE", "0.25") or 0.25)))
    except Exception:
        return 0.25


def split_sentences(text: str) -> List[str]:
    """Split text cleanly into sentences so TTS can start on the first sentence immediately."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", cleaned) if p.strip()]
    return parts or [cleaned]


def is_tts_busy() -> bool:
    """Return True if TTS is generating or playing audio."""
    try:
        from shared_state import get_speaking
        return get_speaking() or _speak_lock.locked()
    except Exception:
        return _speak_lock.locked()


def _generate_gemini_rasalgethi_wav(text: str, output_wav: str, voice_name: str = DEFAULT_GEMINI_VOICE) -> bool:
    """Generate British English (en-GB) Rasalgethi speech via Gemini TTS into a WAV file."""
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key or api_key == "YOUR_GEMINI_API_KEY_HERE":
        return False
    try:
        resp = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-preview-tts:generateContent",
            params={"key": api_key},
            json={
                "contents": [
                    {
                        "parts": [
                            {
                                "text": (
                                    "Speak the following naturally in a refined British English (en-GB) accent: "
                                    + text
                                )
                            }
                        ]
                    }
                ],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": voice_name}
                        }
                    },
                },
            },
            timeout=15,
        )
        if resp.status_code != 200:
            return False
        parts = (resp.json().get("candidates") or [{}])[0].get("content", {}).get("parts") or []
        inline = next((p.get("inlineData") for p in parts if isinstance(p, dict) and p.get("inlineData")), None)
        if not inline or not inline.get("data"):
            return False
        pcm = base64.b64decode(inline["data"])
        mime = inline.get("mimeType", "")
        rate = 24000
        if "rate=" in mime:
            try:
                rate = int(mime.split("rate=")[1].split(";")[0].strip())
            except Exception:
                rate = 24000
        with wave.open(output_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(pcm)
        return os.path.exists(output_wav) and os.path.getsize(output_wav) > 44
    except Exception as e:
        print(f"[TTS] Gemini Rasalgethi error, falling back to Edge en-GB: {e}")
        return False


def _synth_sentence_file(text: str, voice: str, rate: str, pitch: str) -> Optional[str]:
    """Synthesize a single sentence to a temporary MP3/WAV file and return path, or None."""
    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmpfile:
        output_file = tmpfile.name

    use_gemini = (voice or DEFAULT_GEMINI_VOICE).lower() == "rasalgethi"
    success = False
    if use_gemini:
        wav_file = output_file[:-4] + ".wav"
        if _generate_gemini_rasalgethi_wav(text, wav_file, DEFAULT_GEMINI_VOICE):
            try:
                os.remove(output_file)
            except Exception:
                pass
            return wav_file

    if not success:
        edge_voice = DEFAULT_EDGE_FALLBACK_VOICE if use_gemini else voice
        loop = asyncio.new_event_loop()
        try:
            success = loop.run_until_complete(_generate_audio(text, output_file, edge_voice, rate=rate, pitch=pitch))
        finally:
            loop.close()

    if success and os.path.exists(output_file) and os.path.getsize(output_file) > 0:
        return output_file
    if os.path.exists(output_file):
        try:
            os.remove(output_file)
        except Exception:
            pass
    return None


def speak(
    text: str,
    voice: Optional[str] = None,
    rate: Optional[str] = None,
    pitch: Optional[str] = None,
    pause_between: Optional[float] = None,
) -> None:
    """
    Fast streaming text-to-speech function.
    Reads BUDDHA_TTS_VOICE / BUDDHA_TTS_RATE / BUDDHA_TTS_PITCH from .env,
    starts playback on the first sentence immediately while pipelining the next
    sentence, and leaves a short pause between spoken sentences.
    """
    if not text or not text.strip():
        return

    # Check TTS stop flag — skip entirely if stop was requested
    if is_tts_stop_requested():
        clear_tts_stop()
        print("[TTS] Skipped - stop requested")
        return

    # Only one speak at a time - skip if already speaking
    if not _speak_lock.acquire(blocking=False):
        print("[TTS] Skipped - already speaking")
        return

    chosen_voice = (voice or get_tts_voice()).strip()
    chosen_rate = (rate or get_tts_rate()).strip()
    chosen_pitch = (pitch or get_tts_pitch()).strip()
    sentence_pause = get_narration_pause() if pause_between is None else max(0.0, float(pause_between))
    sentences = split_sentences(text)

    temp_files: List[str] = []
    avc = _get_adaptive_volume()

    try:
        if avc:
            try:
                if not avc._is_ducked:
                    avc.on_wake_word()
                vol_info = avc.prepare_for_speech()
                print(
                    f"[TTS] Volume adjusted: {vol_info.get('case', '?')} | "
                    f"orig={vol_info.get('original_volume')}% -> target={vol_info.get('target_volume')}%"
                )
            except Exception as e:
                print(f"[TTS] Volume adjust failed (continuing): {e}")

        next_future: Optional[Tuple[threading.Thread, List[Optional[str]]]] = None

        def _spawn_synth(s_text: str):
            box: List[Optional[str]] = [None]
            def _worker():
                box[0] = _synth_sentence_file(s_text, chosen_voice, chosen_rate, chosen_pitch)
            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            return (t, box)

        for idx, sent in enumerate(sentences):
            if is_tts_stop_requested():
                clear_tts_stop()
                break

            if next_future is not None:
                th, box = next_future
                th.join()
                audio_path = box[0]
                next_future = None
            else:
                audio_path = _synth_sentence_file(sent, chosen_voice, chosen_rate, chosen_pitch)

            if idx + 1 < len(sentences) and not is_tts_stop_requested():
                next_future = _spawn_synth(sentences[idx + 1])

            if audio_path:
                temp_files.append(audio_path)
                print(f"[TTS] Speaking ({chosen_voice}): {sent[:45]}...")
                t_tts0 = _time.perf_counter()
                set_speaking(True)
                try:
                    _play_interruptible(audio_path)
                finally:
                    set_speaking(False)
                    try:
                        from Brain.router import get_latency_tracker
                        lt = get_latency_tracker()
                        lt.record("tts", (_time.perf_counter() - t_tts0) * 1000.0)
                        if idx == len(sentences) - 1:
                            lt.commit_turn()
                    except Exception:
                        pass

                if idx + 1 < len(sentences) and sentence_pause > 0 and not is_tts_stop_requested():
                    _time.sleep(sentence_pause)
            else:
                print("[TTS] No audio generated")

        if next_future is not None:
            th, box = next_future
            th.join()
            if box[0]:
                temp_files.append(box[0])
        print("[TTS] Done speaking")

    except Exception as e:
        print(f"[TTS] Error: {e}")

    finally:
        if avc:
            try:
                avc.restore_after_speech()
            except Exception:
                try:
                    avc._audio._reset_all_app_volumes()
                except Exception:
                    pass
                try:
                    if avc._original_volume is not None:
                        avc._audio.set_volume(avc._original_volume)
                except Exception:
                    pass
                avc._is_adjusted = False
                avc._is_ducked = False
                avc._ducked_originals = {}
                avc._original_volume = None
                avc._adjustment_count = 0

        _speak_lock.release()
        for fpath in temp_files:
            if fpath and os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass


def speak_narration_lines(
    lines: Sequence[str],
    pause_sec: Optional[float] = None,
    voice: Optional[str] = None,
) -> List[str]:
    """Speak separate short narrated lines in order with a short pause between lines."""
    pause = get_narration_pause() if pause_sec is None else max(0.0, float(pause_sec))
    spoken: List[str] = []
    cleaned = [str(ln).strip() for ln in (lines or []) if str(ln).strip()]
    for idx, line in enumerate(cleaned):
        if is_tts_stop_requested():
            clear_tts_stop()
            break
        speak(line, voice=voice)
        spoken.append(line)
        if idx + 1 < len(cleaned) and pause > 0:
            _time.sleep(pause)
    return spoken


def run_voice_test(
    sample_text: Optional[str] = None,
    speak_fn: Optional[Callable[[str, str], Any]] = None,
) -> Dict[str, Any]:
    """Speak one short sample line in each candidate Edge voice plus current .env voice."""
    current = get_tts_voice()
    voices = list(CANDIDATE_EDGE_VOICES)
    if current and current not in voices:
        voices.append(current)

    speaker = speak_fn or (lambda txt, v: speak(txt, voice=v))
    spoken_lines: List[str] = []
    for v in voices:
        if is_tts_stop_requested():
            clear_tts_stop()
            break
        line = sample_text or f"Voice check on {v}."
        speaker(line, v)
        spoken_lines.append(f"{v}: {line}")

    return {
        "status": "success",
        "voices": voices,
        "lines": spoken_lines,
        "response": f"Tested {len(voices)} voices: {', '.join(voices)}.",
    }


if __name__ == "__main__":
    x = input("Enter text: ")
    speak(x)
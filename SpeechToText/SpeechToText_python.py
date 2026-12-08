"""
Speech-to-Text module with Smart Speech Buffer & Interrupt Control.
WAKE WORD ACTIVATED - Say "hey buddha" to start listening.
Executes commands INSTANTLY after wake word — no buffering delay.
Monitors for 4 seconds during execution; new speech cancels + re-executes.

States:
  LISTENING  - Waiting for "hey buddha" wake word
  EXECUTING  - Command running, monitoring mic for interrupts (4 s window)

"buddha stop" at any time → force-stops everything.
"""
import speech_recognition as sr
from colorama import init, Fore
import time
import os

# Import TTS and shared state
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from buddha_config import ASSISTANT_NAME, WAKE_WORD, STOP_PHRASES
from shared_state import (
    get_speaking, show_voice_popup, hide_voice_popup,
    update_voice_text, set_voice_popup_status, show_idle_voice_popup,
)

# Import wake word detector
from SpeechToText.wake_word_detector import WakeWordDetector

# Import speech buffer
from SpeechToText.speech_buffer import (
    get_speech_buffer, BufferState,
    INTERRUPT_LISTEN_TIMEOUT, SILENCE_TIMEOUT,
)

init(autoreset=True)


# ============================================================================
# RAW SPEECH LISTENER (no wake word required)
# ============================================================================

def _listen_raw(recognizer, timeout=4.0, phrase_time_limit=12.0):
    """
    Listen for any speech without requiring a wake word.

    Returns:
        str:             Transcribed text
        SILENCE_TIMEOUT: No speech started within ``timeout`` seconds
        None:            Heard audio but could not transcribe
    """
    with sr.Microphone() as source:
        try:
            audio = recognizer.listen(
                source,
                timeout=timeout,
                phrase_time_limit=phrase_time_limit,
            )
        except sr.WaitTimeoutError:
            return SILENCE_TIMEOUT

    try:
        text = recognizer.recognize_google(audio).lower().strip()
        return text if text else None
    except sr.UnknownValueError:
        return None
    except sr.RequestError as e:
        print(Fore.RED + f"[STT] API error: {e}")
        return None


# ============================================================================
# MAIN LISTEN LOOP
# ============================================================================

def listen():
    """
    Voice command listener with instant execution and 4-second interrupt
    monitor.

    Flow:
      1. LISTENING   → Wait for wake word + command
      2.             → Execute immediately (write to input.txt)
      3. EXECUTING   → Monitor mic for 4 s windows
         - New speech  → cancel current, merge texts, re-execute
         - Stop phrase → cancel everything, return to LISTENING
         - Silence     → keep monitoring until execution finishes
    """

    recognizer = sr.Recognizer()

    # Speed-optimized settings (preserved from original)
    recognizer.energy_threshold = 300
    recognizer.dynamic_energy_threshold = False
    recognizer.pause_threshold = 0.5
    recognizer.phrase_threshold = 0.1
    recognizer.non_speaking_duration = 0.3

    print(Fore.YELLOW + f"{ASSISTANT_NAME} Ready! (Instant Execution mode)")
    print(Fore.CYAN + f"Say '{WAKE_WORD}' to wake me up...")
    print(Fore.CYAN + f"Say '{STOP_PHRASES[0]}' at any time to cancel\n")

    # Quick microphone calibration
    with sr.Microphone() as source:
        recognizer.adjust_for_ambient_noise(source, duration=0.5)
        print(Fore.GREEN + "[OK] Microphone ready\n")

    # Initialize components
    detector = WakeWordDetector(recognizer)
    buffer = get_speech_buffer()

    # Resolve path to input.txt once
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    input_file = os.path.join(base_dir, "input.txt")

    while True:
        try:
            # Skip listening while TTS is speaking or still generating audio
            try:
                from TextToSpeech.Fast_DF_TTS import is_tts_busy
                tts_busy = get_speaking() or is_tts_busy()
            except Exception:
                tts_busy = get_speaking()

            if tts_busy:
                try:
                    from SpeechToText.voiceprint import is_barge_in_enabled, should_trigger_barge_in
                    if is_barge_in_enabled():
                        with sr.Microphone(sample_rate=16000) as _bi_src:
                            _bi_audio = recognizer.listen(_bi_src, timeout=0.25, phrase_time_limit=0.45)
                        if should_trigger_barge_in(_bi_audio.get_raw_data(convert_rate=16000, convert_width=2)):
                            from TextToSpeech.Fast_DF_TTS import request_tts_stop
                            print(Fore.YELLOW + "[Barge-In] Speech detected -> stopping TTS")
                            request_tts_stop()
                            continue
                except Exception:
                    pass
                time.sleep(0.1)
                continue

            # Check whether guided email flow or song-favorite prompt is active
            flow_active = False
            ef = None
            active_followup = None
            followup_label = "Answer"
            try:
                from Brain.email_flow import get_email_flow
                ef = get_email_flow()
                flow_active = ef.is_active()
                if flow_active:
                    active_followup = ef
                    followup_label = "Email Answer"
            except Exception:
                ef = None

            if active_followup is None:
                try:
                    from Tools.Simple_Automations.favorite_songs import get_favorite_prompt
                    fpm = get_favorite_prompt()
                    if fpm.is_active():
                        active_followup = fpm
                        followup_label = "Favorite Answer"
                except Exception:
                    pass

            if active_followup is None:
                try:
                    from Brain.policy import get_approval_manager
                    am = get_approval_manager()
                    if am.is_active():
                        active_followup = am
                        followup_label = "Approval Answer"
                except Exception:
                    pass

            if active_followup is None:
                try:
                    from Brain.outbox import get_outbox
                    ob = get_outbox()
                    if ob.is_followup_active():
                        active_followup = ob
                        followup_label = "Outbox Answer"
                except Exception:
                    pass

            if active_followup is None:
                try:
                    from Brain.background_tasks import get_plan_gate
                    pg = get_plan_gate()
                    if pg.is_active():
                        active_followup = pg
                        followup_label = "Plan Answer"
                except Exception:
                    pass

            state = buffer.state

            # ────────────────────────────────────────────────────────
            # STATE 1: LISTENING — active follow-up (20s no-wake-word) OR wake word
            # ────────────────────────────────────────────────────────
            if state == BufferState.LISTENING:
                remaining_win = (
                    active_followup.ensure_post_tts_window(20.0)
                    if active_followup is not None
                    else None
                )
                if remaining_win is not None and active_followup is not None:
                    show_voice_popup()
                    set_voice_popup_status(f"Listening ({int(remaining_win)}s)...")
                    raw_ans = _listen_raw(
                        recognizer,
                        timeout=remaining_win,
                        phrase_time_limit=15.0,
                    )

                    if get_speaking():
                        continue
                    if raw_ans is SILENCE_TIMEOUT or not raw_ans:
                        continue

                    if active_followup.is_echo_of_question(raw_ans):
                        print(Fore.YELLOW + f"[FollowUp] Ignored echo: '{raw_ans}'")
                        continue

                    is_w, _ = detector._is_wake_word(raw_ans)
                    if is_w:
                        stripped = detector._extract_command_from_wake(raw_ans)
                        raw_ans = stripped or raw_ans

                    if buffer.is_stop_command(raw_ans):
                        print(Fore.RED + "[STOP] Stop command detected")
                        buffer.force_stop()
                        hide_voice_popup()
                        show_idle_voice_popup()
                        continue

                    print(Fore.MAGENTA + f"{followup_label}: {raw_ans}")
                    buffer.start_immediate_execution(raw_ans)
                    with open(input_file, "w") as f:
                        f.write(raw_ans)
                    update_voice_text(raw_ans)
                    set_voice_popup_status("Processing...")
                    continue

                t_stt0 = time.perf_counter()
                command = detector.get_command()

                if not command:
                    continue

                try:
                    from Brain.router import get_latency_tracker
                    get_latency_tracker().record("stt", (time.perf_counter() - t_stt0) * 1000.0)
                except Exception:
                    pass

                # Skip if TTS started speaking while we were collecting
                if get_speaking():
                    print(Fore.YELLOW + "[SKIP] Ignored (TTS speaking)")
                    continue

                # Check for stop command as the initial command
                if buffer.is_stop_command(command):
                    print(Fore.RED + "[STOP] Stop command detected")
                    buffer.force_stop()
                    hide_voice_popup()
                    show_idle_voice_popup()
                    continue

                # ── INSTANT EXECUTION — no buffering delay ──
                print(Fore.MAGENTA + f"Command: {command}")
                buffer.start_immediate_execution(command)

                with open(input_file, "w") as f:
                    f.write(command)

                update_voice_text(command)
                set_voice_popup_status("Processing...")
                print(Fore.GREEN + "[OK] Command sent for execution")

            # ────────────────────────────────────────────────────────
            # STATE 2: EXECUTING — monitor for interrupts (4 s window)
            # ────────────────────────────────────────────────────────
            elif state == BufferState.EXECUTING:
                # Check if execution already completed
                if buffer.execution_done.is_set():
                    show_idle_voice_popup()
                    continue

                # During active email flow, do NOT merge interrupt speech; just wait cleanly
                if flow_active:
                    time.sleep(0.1)
                    continue

                # Listen for interruptions (4 s timeout)
                result = _listen_raw(
                    recognizer,
                    timeout=INTERRUPT_LISTEN_TIMEOUT,
                    phrase_time_limit=12.0,
                )

                # Re-check if execution completed during listen
                if buffer.execution_done.is_set():
                    show_idle_voice_popup()
                    continue

                if result is SILENCE_TIMEOUT or result is None:
                    # Silence or unintelligible — keep monitoring
                    continue

                # ── Got speech during execution ──
                if buffer.is_stop_command(result):
                    # HIGHEST PRIORITY: force stop everything
                    print(Fore.RED + "[STOP] Stop during execution!")
                    buffer.force_stop()
                    set_voice_popup_status("Stopped")
                    time.sleep(0.5)
                    hide_voice_popup()
                    show_idle_voice_popup()
                else:
                    # New speech → cancel current execution, queue re-execute
                    print(
                        Fore.YELLOW
                        + f"[Interrupt] New speech during execution: '{result}'"
                    )
                    buffer.interrupt_execution(result)
                    show_voice_popup()
                    update_voice_text(buffer.accumulated_text)
                    set_voice_popup_status("Re-processing...")

        except KeyboardInterrupt:
            print(Fore.YELLOW + f"\n[{ASSISTANT_NAME}] Speech recognition stopped")
            break
        except Exception as e:
            print(Fore.RED + f"[ERROR] {e}")
            continue


# ============================================================================
# LEGACY (backward compatibility)
# ============================================================================
def listen_once() -> str:
    """
    Listen for a single command without wake word (for testing/direct use).
    
    Returns:
        Transcribed command string
    """
    recognizer = sr.Recognizer()
    recognizer.energy_threshold = 300
    recognizer.pause_threshold = 0.5
    
    with sr.Microphone() as source:
        print(Fore.GREEN + "Listening (direct mode)...")
        try:
            audio = recognizer.listen(source, timeout=5, phrase_time_limit=5)
            text = recognizer.recognize_google(audio).lower().strip()
            return text
        except:
            return ""


if __name__ == "__main__":
    listen()
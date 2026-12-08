"""
Smart Speech Buffer & Interrupt Control for BUDDHA Voice Assistant.

Commands execute INSTANTLY after wake word detection (no pre-execution
buffering delay).  During execution a 4-second interrupt window monitors
the microphone.  If new speech is detected, the current execution is
cancelled and the merged text is re-executed immediately.

State Machine:
  LISTENING  → wake word + command          → EXECUTING  (instant)
  EXECUTING  → 4 s silence                  → keep running / wait for done
  EXECUTING  → new speech                   → cancel + re-execute (merged text)
  EXECUTING  → "buddha stop"                → LISTENING  (cancel everything)
  EXECUTING  → execution completes normally → LISTENING

Priority:
  1. "buddha stop"  (highest — force-stops everything)
  2. New speech during execution  (cancel + merge + re-execute)
  3. Normal execution completion
"""

import os
import sys
import threading
import time
from enum import Enum
from typing import Optional
from difflib import SequenceMatcher

# Add parent directory for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from colorama import Fore
from buddha_config import STOP_PHRASES


# ============================================================================
# CONSTANTS
# ============================================================================

class BufferState(Enum):
    LISTENING = "listening"
    EXECUTING = "executing"

STOP_SIMILARITY_THRESHOLD = 0.70

# How long to listen for interrupt speech during execution (seconds)
INTERRUPT_LISTEN_TIMEOUT = 4.0

# Sentinel returned by _listen_raw to distinguish silence timeout from
# unintelligible audio (both return no text, but have different meanings)
SILENCE_TIMEOUT = "__SILENCE_TIMEOUT__"


# ============================================================================
# SPEECH BUFFER
# ============================================================================

class SpeechBuffer:
    """
    Thread-safe speech buffer with two-state machine.

    Initial commands execute immediately — no delay.
    During execution, a 4-second microphone window checks for
    new speech.  If detected, the current execution is cancelled,
    the texts are merged, and the merged command is re-executed
    through the ``consume_reexec()`` handshake with ``check_inputs()``.
    """

    def __init__(self):
        self._state = BufferState.LISTENING
        self._accumulated_text = ""
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._execution_done = threading.Event()
        # Holds merged text for re-execution after an interrupt
        self._reexecute_text = ""

    # ── Properties ──

    @property
    def state(self) -> BufferState:
        with self._lock:
            return self._state

    @property
    def accumulated_text(self) -> str:
        with self._lock:
            return self._accumulated_text

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    @property
    def execution_done(self) -> threading.Event:
        return self._execution_done

    # ── State Transitions ──

    def start_immediate_execution(self, text: str):
        """
        Execute a command instantly — no buffering delay.
        LISTENING → EXECUTING.
        """
        with self._lock:
            self._accumulated_text = text.strip()
            self._state = BufferState.EXECUTING
            self._cancel_event.clear()
            self._execution_done.clear()
            self._reexecute_text = ""
        print(Fore.GREEN + f"[Buffer] Execute now: '{text.strip()}'")

    def interrupt_execution(self, new_text: str):
        """
        New speech detected during execution.
        Cancels the running command, merges texts, and queues
        the merged text for immediate re-execution.
        State stays EXECUTING (check_inputs + listen loop cooperate).
        During an active guided email flow, do NOT cancel or merge answers.
        """
        try:
            from Brain.email_flow import get_email_flow
            if get_email_flow().is_active():
                return
        except Exception:
            pass
        try:
            from Tools.Simple_Automations.favorite_songs import get_favorite_prompt
            if get_favorite_prompt().is_active():
                return
        except Exception:
            pass
        try:
            from Brain.policy import get_approval_manager
            if get_approval_manager().is_active():
                return
        except Exception:
            pass
        try:
            from Brain.outbox import get_outbox
            if get_outbox().is_followup_active():
                return
        except Exception:
            pass
        try:
            from Brain.background_tasks import get_plan_gate
            if get_plan_gate().is_active():
                return
        except Exception:
            pass

        with self._lock:
            self._cancel_event.set()
            new_text = new_text.strip()
            if self._accumulated_text:
                merged = self._accumulated_text + " " + new_text
            else:
                merged = new_text
            self._accumulated_text = merged
            self._reexecute_text = merged
            self._execution_done.clear()

        # Stop TTS immediately
        try:
            from shared_state import request_tts_stop
            request_tts_stop()
        except Exception:
            pass

        print(Fore.YELLOW + f"[Buffer] Interrupted → will re-execute: '{merged}'")

    def consume_reexec(self) -> str:
        """
        Called by ``check_inputs()`` after ``Automation_Brain`` returns.
        Returns the pending re-execution text (if any) and resets the
        cancel flag so the next execution proceeds normally.
        Returns empty string when nothing is pending.
        """
        with self._lock:
            text = self._reexecute_text
            self._reexecute_text = ""
            if text:
                self._cancel_event.clear()
                self._execution_done.clear()
            return text

    def force_stop(self):
        """
        Force stop everything (highest priority).
        ANY STATE → LISTENING.
        Triggered by "buddha stop" command.
        """
        with self._lock:
            self._cancel_event.set()
            self._accumulated_text = ""
            self._reexecute_text = ""
            self._state = BufferState.LISTENING
            self._execution_done.set()

        # Clear active email flow and favorite prompt cleanly on force stop
        try:
            from Brain.email_flow import get_email_flow
            get_email_flow().reset()
        except Exception:
            pass
        try:
            from Tools.Simple_Automations.favorite_songs import get_favorite_prompt
            get_favorite_prompt().reset()
        except Exception:
            pass
        try:
            from Brain.policy import get_approval_manager
            get_approval_manager().reset()
        except Exception:
            pass
        try:
            from Brain.outbox import get_outbox
            get_outbox().reset_followup()
        except Exception:
            pass
        try:
            from Brain.background_tasks import get_plan_gate
            get_plan_gate().reset()
        except Exception:
            pass

        # Stop TTS
        try:
            from shared_state import request_tts_stop
            request_tts_stop()
        except Exception:
            pass

        print(Fore.RED + "[Buffer] FORCE STOP — returned to listening")

    def try_complete_execution(self) -> bool:
        """
        Mark execution as normally complete.
        EXECUTING → LISTENING.
        Returns True if the transition happened (state was still EXECUTING
        and no re-execution is pending).
        Returns False if state already changed (interrupted / force-stopped)
        or a re-execution is queued.
        """
        with self._lock:
            if self._state == BufferState.EXECUTING and not self._reexecute_text:
                self._accumulated_text = ""
                self._state = BufferState.LISTENING
                self._execution_done.set()
                return True
            return False

    def is_cancelled(self) -> bool:
        """Check if cancellation was requested."""
        return self._cancel_event.is_set()

    # ── Stop Command Detection ──

    @staticmethod
    def is_stop_command(text: str) -> bool:
        """
        Check if text contains a 'buddha stop' (or variant) command.
        Uses exact substring match + guarded fuzzy matching on short stop utterances.
        """
        text_lower = (text or "").lower().strip()
        if not text_lower:
            return False

        # Exact substring match
        for phrase in STOP_PHRASES:
            if phrase in text_lower:
                return True

        # Fuzzy match ONLY for short utterances so phrases like "hey buddha please ..."
        # never false-match "hey buddha stop"
        words = text_lower.split()
        if 2 <= len(words) <= 4:
            stop_stems = ("stop", "halt", "cancel", "abort", "shut")
            has_stop_stem = any(st in text_lower for st in stop_stems)
            for n in (3, 2):
                if len(words) >= n:
                    potential = " ".join(words[:n])
                    for phrase in STOP_PHRASES:
                        score = SequenceMatcher(None, potential, phrase).ratio()
                        if score >= 0.80 or (has_stop_stem and score >= STOP_SIMILARITY_THRESHOLD):
                            return True

        return False


# ============================================================================
# SINGLETON ACCESS
# ============================================================================

_speech_buffer: Optional[SpeechBuffer] = None
_singleton_lock = threading.Lock()


def get_speech_buffer() -> SpeechBuffer:
    """Get the global SpeechBuffer singleton."""
    global _speech_buffer
    with _singleton_lock:
        if _speech_buffer is None:
            _speech_buffer = SpeechBuffer()
        return _speech_buffer

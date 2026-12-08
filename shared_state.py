"""
Shared state module for coordinating between TTS and Speech Recognition.
Prevents the microphone from hearing its own TTS output.
Also tracks listening state for wake word detection.
"""
import threading

# Flag to indicate if TTS is currently speaking
is_speaking = False

# Flag to indicate if actively listening for command (after wake word)
is_listening_for_command = False

# Pending command being processed (for interruption handling)
pending_command = ""

# Current BUDDHA state for UI
buddha_state = "idle"  # idle, listening, processing, speaking

_lock = threading.Lock()


def set_speaking(state: bool):
    """Set the speaking state and update UI orb."""
    global is_speaking
    with _lock:
        is_speaking = bool(state)
        next_ui = "speaking" if is_speaking else ("listening" if is_listening_for_command else "idle")
    set_buddha_state(next_ui)


def get_speaking() -> bool:
    """Check if TTS is currently speaking"""
    with _lock:
        return is_speaking


def set_listening(state: bool):
    """Set the listening for command state and update UI orb."""
    global is_listening_for_command
    with _lock:
        is_listening_for_command = bool(state)
        next_ui = "speaking" if is_speaking else ("listening" if is_listening_for_command else "idle")
    set_buddha_state(next_ui)


def get_listening() -> bool:
    """Check if actively listening for command"""
    with _lock:
        return is_listening_for_command


def set_error_state(active: bool = True):
    """Transition the UI orb to error (red) or restore current speaking/listening/idle state."""
    if active:
        set_buddha_state("error")
        return
    with _lock:
        next_ui = "speaking" if is_speaking else ("listening" if is_listening_for_command else "idle")
    set_buddha_state(next_ui)


def set_pending_command(command: str):
    """Set the pending command being processed"""
    global pending_command
    with _lock:
        pending_command = command


def get_pending_command() -> str:
    """Get the pending command"""
    with _lock:
        return pending_command


def clear_pending_command():
    """Clear the pending command"""
    global pending_command
    with _lock:
        pending_command = ""


# ============================================================================
# BUDDHA UI INTEGRATION
# ============================================================================

def set_buddha_state(state: str):
    """Set BUDDHA state and update UI orb if available."""
    global buddha_state
    norm = (state or "idle").strip().lower()
    if norm == "processing":
        norm = "working"
    with _lock:
        buddha_state = norm
    try:
        from UI.buddha_ui import set_state
        set_state(norm)
    except Exception:
        pass
    try:
        from UI.voice_popup import set_popup_orb_state
        set_popup_orb_state(norm)
    except Exception:
        pass


def get_buddha_state() -> str:
    """Get current BUDDHA state."""
    with _lock:
        return buddha_state


def ui_message(role: str, content: str):
    """Send a message to the UI."""
    try:
        from UI.buddha_ui import add_message
        add_message(role, content)
    except:
        pass  # UI not available


def ui_user_message(content: str):
    """Send a user message to UI."""
    ui_message("user", content)


def ui_buddha_message(content: str):
    """Send a BUDDHA response to UI."""
    ui_message("buddha", content)


def ui_tool_message(content: str):
    """Send a tool result to UI."""
    ui_message("tool", content)


def ui_system_message(content: str):
    """Send a system message to UI."""
    ui_message("system", content)


# ============================================================================
# VOICE POPUP INTEGRATION
# ============================================================================

def show_voice_popup():
    """Show the compact voice activation popup."""
    try:
        from UI.voice_popup import show_voice_popup as _show
        _show()
    except:
        pass


def hide_voice_popup():
    """Hide the voice popup."""
    try:
        from UI.voice_popup import hide_voice_popup as _hide
        _hide()
    except:
        pass


def update_voice_text(text: str):
    """Update the text shown in voice popup."""
    try:
        from UI.voice_popup import update_voice_text as _update
        _update(text)
    except:
        pass


def set_voice_popup_status(status: str):
    """Set voice popup status text."""
    try:
        from UI.voice_popup import set_popup_status as _set
        _set(status)
    except:
        pass


def show_idle_voice_popup():
    """Show popup in idle state - stopped animation, 'Say hey buddha' text."""
    try:
        from UI.voice_popup import show_idle_popup as _idle
        _idle()
    except:
        pass


def show_results_in_popup(title: str, content: str, auto_hide_seconds: int = 20):
    """Display results in the expandable voice popup panel."""
    try:
        from UI.voice_popup import show_results_in_popup as _show_results
        _show_results(title, content, auto_hide_seconds)
    except:
        pass


def collapse_popup_results():
    """Collapse the voice popup results panel."""
    try:
        from UI.voice_popup import collapse_popup_results as _collapse
        _collapse()
    except:
        pass


# ============================================================================
# MULTI-TASK QUEUE STATE
# ============================================================================

# ============================================================================
# WAKE WORD AUDIO DUCKING STATE
# ============================================================================

# When True, other apps are ducked (quiet) — set on wake word, cleared after TTS
_wake_ducking_active = False


def set_wake_ducking(active: bool):
    """Set whether audio ducking is active (wake word detected → other apps quiet)."""
    global _wake_ducking_active
    with _lock:
        _wake_ducking_active = active


def get_wake_ducking() -> bool:
    """Check if audio ducking is currently active."""
    with _lock:
        return _wake_ducking_active


# Track active multi-task processing
_task_queue_active = False
_task_queue_total = 0
_task_queue_completed = 0

def set_task_queue_status(active: bool, total: int = 0, completed: int = 0):
    """Update multi-task queue status for UI display."""
    global _task_queue_active, _task_queue_total, _task_queue_completed
    with _lock:
        _task_queue_active = active
        _task_queue_total = total
        _task_queue_completed = completed
    
    if active and total > 1:
        ui_system_message(f"Processing task {completed + 1} of {total}...")


def get_task_queue_status() -> dict:
    """Get current multi-task queue status."""
    with _lock:
        return {
            "active": _task_queue_active,
            "total": _task_queue_total,
            "completed": _task_queue_completed,
        }


def is_multi_task_active() -> bool:
    """Check if multi-task processing is currently active."""
    with _lock:
        return _task_queue_active


# ============================================================================
# TTS INTERRUPT CONTROL (for "buddha stop" / speech interruption)
# ============================================================================

_tts_stop_requested = False


def request_tts_stop():
    """Signal that TTS should stop immediately (called on 'buddha stop' or interrupt)."""
    global _tts_stop_requested
    with _lock:
        _tts_stop_requested = True


def clear_tts_stop():
    """Clear the TTS stop flag (called after TTS acknowledges the stop)."""
    global _tts_stop_requested
    with _lock:
        _tts_stop_requested = False


def is_tts_stop_requested() -> bool:
    """Check if TTS stop has been requested."""
    with _lock:
        return _tts_stop_requested

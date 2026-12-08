# ============================================================================
# FIX: Force UTF-8 stdout/stderr BEFORE any other imports touch sys.stdout.
# Prevents cp1252 UnicodeEncodeError on Windows consoles for emojis, Unicode.
# Uses reconfigure() to modify in-place (avoids closing the underlying buffer).
# ============================================================================
import sys
import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

from buddha_config import ASSISTANT_NAME
from Automations.Automation_Brain import Automation_Brain
from Tools.Simple_Automations.battery import battery_Alert
from Tools.Simple_Automations.active_window import start_window_monitor, get_current_context, log_window_change
from SpeechToText.SpeechToText_python import listen
from shared_state import ui_user_message, ui_buddha_message, ui_system_message, set_buddha_state, show_idle_voice_popup
import threading
import time
import atexit
import signal

# Fix Qt DPI scaling + Windows per-monitor DPI awareness so UIA, mss, and pyautogui share exact pixels
os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "1"
try:
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

from notification import Alert

# Adaptive Volume Control for BUDDHA
def _init_adaptive_volume():
    """Pre-initialize adaptive volume controller at startup."""
    try:
        from Laptop_Controls.adaptive_volume import get_adaptive_volume
        avc = get_adaptive_volume()
        vol = avc.get_system_volume()
        print(f"[BUDDHA] Adaptive volume control ready (system vol: {vol}%)")
        return avc
    except Exception as e:
        print(f"[BUDDHA] Adaptive volume unavailable: {e}")
        return None

def clear_input():
    """Clear input.txt to reset state"""
    with open("input.txt", "w") as f:
        f.write("")
    print("[BUDDHA] input.txt cleared")

def check_inputs():
    """Monitor input.txt for new commands and process them.
    
    Integrates with the Smart Speech Buffer:
    - Executes commands immediately (no buffering delay)
    - After execution, checks for re-execution requests (user spoke during execution)
    - Loops re-execution until no more pending speech
    - "buddha stop" force-cancels at any point
    """
    from SpeechToText.speech_buffer import get_speech_buffer

    buffer = get_speech_buffer()
    last_command = ""
    last_command_time = 0
    DEBOUNCE_SECONDS = 2  # Prevent same command within 2 seconds
    
    while True:

        try:
            with open("input.txt", "r") as file:
                current_command = file.read().strip().lower()
            
            # Only process if there's a non-empty command
            if current_command:
                current_time = time.time()
                
                # Check for duplicate command within debounce window
                if current_command == last_command and (current_time - last_command_time) < DEBOUNCE_SECONDS:
                    print(f"[BUDDHA] Skipping duplicate command: {current_command}")
                    # Still clear input.txt
                    with open("input.txt", "w") as f:
                        f.write("")
                    time.sleep(0.3)
                    continue
                
                print(f"[BUDDHA] Processing command: {current_command}")
                
                # Send to UI
                ui_user_message(current_command)
                set_buddha_state("processing")
                
                # CLEAR input.txt IMMEDIATELY to prevent re-processing
                with open("input.txt", "w") as f:
                    f.write("")
                
                # Update tracking
                last_command = current_command
                last_command_time = current_time
                
                # ── Pre-execution cancel check ──
                if buffer.is_cancelled():
                    print("[BUDDHA] Command cancelled before execution")
                    continue
                
                # ── Execute the command ──
                Automation_Brain(current_command)
                
                # ── Re-execution loop ──
                # If the user spoke during execution, consume_reexec()
                # returns the merged text.  Re-execute immediately and
                # keep looping until no more pending speech.
                while True:
                    reexec = buffer.consume_reexec()
                    if not reexec:
                        break
                    print(f"[BUDDHA] Re-executing (merged): {reexec}")
                    ui_user_message(reexec)
                    set_buddha_state("processing")
                    last_command = reexec
                    last_command_time = time.time()
                    Automation_Brain(reexec)
                
                # ── Post-execution ──
                if buffer.try_complete_execution():
                    print("[BUDDHA] Command completed. Listening...\n")
                    set_buddha_state("idle")
                    show_idle_voice_popup()
                else:
                    # Force-stopped or state changed externally
                    print("[BUDDHA] Command finished (was stopped)")
                
        except FileNotFoundError:
            pass  # File doesn't exist yet
        except Exception as e:
            print(f"[BUDDHA] Error: {e}")
            try:
                buffer.try_complete_execution()
            except Exception:
                pass
            
        time.sleep(0.3)  # Check every 300ms


def start_buddha_threads():
    """Start BUDDHA voice and command processing in background threads."""
    # Clear input.txt on startup
    clear_input()
    
    print("[BUDDHA] Starting voice assistant...")
    
    # Initialize adaptive volume control (pre-warm COM interfaces)
    _init_adaptive_volume()

    # Pre-warm all Ollama LLM models into GPU VRAM NOW (background, non-blocking).
    # Without this, the first command after startup stalls for 30-100s while the
    # model loads from disk. With this, models are already hot before you speak.
    try:
        from Brain.model_prewarm import prewarm_models_async
        prewarm_models_async()
        print("[BUDDHA] LLM model pre-warming started in background (GPU warming...)")
    except Exception as e:
        print(f"[BUDDHA] Model pre-warming skipped: {e}")

    # Start active window monitoring (detects current app/website)
    start_window_monitor(callback=log_window_change, interval=1.0)
    print("[BUDDHA] Active window detection enabled")
    
    t1 = threading.Thread(target=listen, daemon=True)
    t2 = threading.Thread(target=check_inputs, daemon=True)
    t3 = threading.Thread(target=battery_Alert, daemon=True)  # Battery monitoring
    t1.start()
    t2.start()
    t3.start()
    
    # Start Telegram bot in background
    try:
        from telegram_bot import start_telegram_thread
        start_telegram_thread()
        print("[BUDDHA] Telegram bot started in background")
    except Exception as e:
        print(f"[BUDDHA] Telegram bot skipped: {e}")

    # Start Stage 1 global Kill Switch (Ctrl+Alt+Backspace)
    try:
        from Brain.guards import start_kill_switch
        if start_kill_switch():
            print("[BUDDHA] Kill switch active (Ctrl+Alt+Backspace)")
    except Exception as e:
        print(f"[BUDDHA] Kill switch skipped: {e}")

    # Start Stage 4 lightweight Proactive Scheduler (reminders, briefing, 05:00 overnight prep)
    try:
        from Brain.scheduler import start_scheduler
        start_scheduler()
        print("[BUDDHA] Proactive scheduler active")
    except Exception as e:
        print(f"[BUDDHA] Scheduler skipped: {e}")

    # Resume any checkpointed Stage 5 background tasks interrupted by restart/crash
    try:
        from Brain.background_tasks import get_task_runner
        resumed = get_task_runner().resume_pending_tasks()
        if resumed:
            print(f"[BUDDHA] Resumed {resumed} checkpointed background task(s)")
    except Exception as e:
        print(f"[BUDDHA] Background task resume skipped: {e}")

    # Start Stage 6 lightweight text clipboard history watcher (last 500, secret-filtered)
    try:
        from Brain.memory_store import get_memory_store
        get_memory_store().start_clipboard_watcher(interval=2.5)
        print("[BUDDHA] Clipboard history watcher active")
    except Exception as e:
        print(f"[BUDDHA] Clipboard watcher skipped: {e}")
    
    return t1, t2, t3


def buddha():
    # Register cleanup for normal exit
    atexit.register(clear_input)
    
    # Handle Ctrl+C gracefully
    def signal_handler(sig, frame):
        print("\n[BUDDHA] Shutting down...")
        clear_input()
        sys.exit(0)
    
    signal.signal(signal.SIGINT, signal_handler)
    
    # Show startup notification
    Alert(f"{ASSISTANT_NAME} is ready!")
    
    # Start BUDDHA threads first (voice + commands)
    threads = start_buddha_threads()
    
    # Try to start ONLY the compact voice popup (not the main UI window)
    try:
        from PyQt6.QtWidgets import QApplication
        from UI.voice_popup import create_popup as create_voice_popup, PYQT_AVAILABLE
        
        if PYQT_AVAILABLE:
            print("[Voice Popup] Starting...")
            app = QApplication(sys.argv)
            app.setStyle("Fusion")
            
            # Create ONLY the compact voice popup (hidden initially)
            voice_popup = create_voice_popup(app)
            
            # Store reference for messaging
            import UI.voice_popup as popup_module
            popup_module._voice_popup = voice_popup
            popup_module._app = app
            
            print("[Voice Popup] [OK] Ready (shows on wake word)")
            
            # Run Qt event loop (this blocks until app closes)
            sys.exit(app.exec())
        else:
            print("[BUDDHA] PyQt6 not available, running without popup")
            threads[0].join()
            threads[1].join()
            
    except ImportError as e:
        print(f"[BUDDHA] Voice popup not available: {e}")
        threads[0].join()
        threads[1].join()
    except Exception as e:
        print(f"[BUDDHA] Error starting voice popup: {e}")
        threads[0].join()
        threads[1].join()


if __name__ == "__main__":
    buddha()






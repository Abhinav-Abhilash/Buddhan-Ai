"""
Telegram Bot for BUDDHA — Remote Text Extension (@Buddha_101bot)
Telegram = typing remotely from your phone/desktop instead of speaking.
Shares the exact Automation_Brain / PrimaryBrain / Memory / Tools pipeline,
captures replies without playing speaker audio out loud, and supports
/memory, /schedule, /screen, /status, and optional TELEGRAM_ALLOWED_USER_IDS lock.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import threading
from datetime import datetime
from typing import Set

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from buddha_config import ADDRESS_AS, ASSISTANT_NAME

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ============================================================================
# CONFIG
# ============================================================================
BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()

def _parse_allowed_ids() -> Set[int]:
    raw = (os.getenv("TELEGRAM_ALLOWED_USER_IDS") or "").strip()
    ids: Set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if p.isdigit():
            ids.add(int(p))
    return ids


ALLOWED_USER_IDS = _parse_allowed_ids()
_known_chat_ids: Set[int] = set(ALLOWED_USER_IDS)
_env_chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
if _env_chat.isdigit():
    _known_chat_ids.add(int(_env_chat))


def notify_telegram_users(message: str) -> bool:
    """Push an async completion notification to known Telegram chat IDs."""
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or BOT_TOKEN or "").strip()
    if not token or not message or "YOUR_" in token:
        return False
    targets = set(_known_chat_ids)
    if not targets:
        return False
    import requests
    sent_any = False
    for cid in list(targets):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": cid, "text": str(message)[:4000]},
                timeout=8,
            )
            if r.status_code == 200:
                sent_any = True
        except Exception:
            pass
    return sent_any

logging.basicConfig(format="[Telegram] %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ============================================================================
# THREAD-SAFE RESPONSE CAPTURE
# ============================================================================
_telegram_threads: Set[int] = set()
_thread_responses = {}
_active_telegram_calls = 0
_lock = threading.Lock()

_original_speak = None
_original_speak_async = None
_original_ui_buddha = None
_original_ui_tool = None
_patched = False


def _record_response(tid: int, text: str, prefix: str = ""):
    if not text:
        return
    clean = str(text).strip()
    if not clean:
        return
    with _lock:
        _thread_responses.setdefault(tid, []).append(f"{prefix}{clean}" if prefix else clean)


def _patched_speak(text):
    """Capture spoken replies when called on a Telegram worker thread (suppresses laptop audio)."""
    tid = threading.current_thread().ident
    with _lock:
        is_telegram = tid in _telegram_threads
        suppressed = _active_telegram_calls > 0

    if is_telegram:
        _record_response(tid, text)
        safe = str(text).encode("ascii", errors="replace").decode()
        print(f"[Telegram -> Brain] Response: {safe}")
    elif not suppressed and _original_speak:
        _original_speak(text)


def _patched_speak_async(text):
    """Capture IntentRouter.speak_async on Telegram thread instead of playing laptop speakers."""
    tid = threading.current_thread().ident
    with _lock:
        is_telegram = tid in _telegram_threads

    if is_telegram:
        _record_response(tid, text)
        safe = str(text).encode("ascii", errors="replace").decode()
        print(f"[Telegram -> Brain] Async Response: {safe}")
    elif _original_speak_async:
        _original_speak_async(text)


def _patched_ui_buddha(text):
    tid = threading.current_thread().ident
    with _lock:
        is_telegram = tid in _telegram_threads

    if is_telegram:
        _record_response(tid, text)

    if _original_ui_buddha:
        try:
            _original_ui_buddha(text)
        except Exception:
            pass


def _patched_ui_tool(title, content=None):
    tid = threading.current_thread().ident
    with _lock:
        is_telegram = tid in _telegram_threads

    if is_telegram:
        msg = f"{title}: {content}" if content else str(title)
        _record_response(tid, msg)

    if _original_ui_tool:
        try:
            _original_ui_tool(title, content) if content is not None else _original_ui_tool(title)
        except Exception:
            pass


def setup_patches():
    """Patch TTS and shared_state callbacks across modules ONCE."""
    global _original_speak, _original_speak_async, _original_ui_buddha, _original_ui_tool, _patched
    if _patched:
        return
    _patched = True

    try:
        import TextToSpeech.Fast_DF_TTS as tts
        _original_speak = tts.speak
        tts.speak = _patched_speak
    except Exception as e:
        print(f"[Telegram] Could not patch Fast_DF_TTS: {e}")

    try:
        import shared_state
        _original_ui_buddha = shared_state.ui_buddha_message
        _original_ui_tool = getattr(shared_state, "ui_tool_message", None)
        shared_state.ui_buddha_message = _patched_ui_buddha
        if hasattr(shared_state, "ui_tool_message"):
            shared_state.ui_tool_message = _patched_ui_tool
    except Exception as e:
        print(f"[Telegram] Could not patch shared_state: {e}")

    # Update already-imported references if loaded before setup_patches()
    for mod_name in ("Automations.Automation_Brain", "Brain.primary_brain", "Brain.secondary_brain", "Brain.intent_router"):
        mod = sys.modules.get(mod_name)
        if not mod:
            continue
        if hasattr(mod, "speak"):
            mod.speak = _patched_speak
        if hasattr(mod, "speak_async"):
            if _original_speak_async is None:
                _original_speak_async = mod.speak_async
            mod.speak_async = _patched_speak_async
        if hasattr(mod, "ui_buddha_message"):
            mod.ui_buddha_message = _patched_ui_buddha
        if hasattr(mod, "ui_tool_message"):
            mod.ui_tool_message = _patched_ui_tool

    # Also ensure Brain.intent_router has patched speak_async on first import
    try:
        import Brain.intent_router as ir
        if ir.speak_async is not _patched_speak_async:
            _original_speak_async = ir.speak_async
            ir.speak_async = _patched_speak_async
    except Exception:
        pass


# ============================================================================
# BRAIN EXECUTION — Exact same pipeline as voice input
# ============================================================================
def process_through_brain(user_input: str) -> str:
    """Process text through Automation_Brain identically to voice input."""
    global _active_telegram_calls
    setup_patches()
    tid = threading.current_thread().ident

    with _lock:
        _telegram_threads.add(tid)
        _thread_responses[tid] = []
        _active_telegram_calls += 1

    safe_input = user_input.encode("ascii", errors="replace").decode()
    print(f"\n{'='*50}")
    print(f"[Telegram Input] {safe_input}")
    print(f"{'='*50}")

    try:
        from Automations.Automation_Brain import Automation_Brain
        # Ensure module-level references are patched even if Automation_Brain just loaded
        import Automations.Automation_Brain as ab_mod
        ab_mod.speak = _patched_speak
        ab_mod.ui_buddha_message = _patched_ui_buddha
        ab_mod.ui_tool_message = _patched_ui_tool
        try:
            import Brain.primary_brain as pb_mod
            pb_mod.speak = _patched_speak
            pb_mod.ui_buddha_message = _patched_ui_buddha
        except Exception:
            pass
        Automation_Brain(user_input)
    except Exception as e:
        safe_err = str(e).encode("ascii", errors="replace").decode()
        print(f"[Telegram -> Brain] Error: {safe_err}")
        return f"Sorry {ADDRESS_AS}, something went wrong: {str(e)[:150]}"
    finally:
        with _lock:
            responses = _thread_responses.pop(tid, [])
            _telegram_threads.discard(tid)
            _active_telegram_calls = max(0, _active_telegram_calls - 1)

    # Deduplicate consecutive identical messages (e.g. ui_buddha_message + speak)
    deduped = []
    for r in responses:
        if not deduped or deduped[-1] != r:
            deduped.append(r)

    print(f"[Telegram] Captured {len(deduped)} response(s)")
    if deduped:
        return deduped[-1]
    return f"Done, {ADDRESS_AS}."


def _is_authorized(update: Update) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    uid = update.effective_user.id if update.effective_user else None
    return uid in ALLOWED_USER_IDS


# ============================================================================
# TELEGRAM HANDLERS
# ============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("Unauthorized user.")
        return
    if update.effective_chat:
        _known_chat_ids.add(update.effective_chat.id)
    user = update.effective_user
    uid_note = f"\nYour Telegram ID: {user.id} (set TELEGRAM_ALLOWED_USER_IDS={user.id} in .env to lock access)" if not ALLOWED_USER_IDS else ""
    await update.message.reply_text(
        f"Hey {user.first_name}! I'm {ASSISTANT_NAME}.\n\n"
        "Send any command or question just like speaking aloud:\n"
        "- Open/control apps (Spotify, Discord/Meet/WhatsApp mic)\n"
        "- Screen vision & /screen live screenshot\n"
        "- God's Eye 3D airspace, closest plane, ISS, Starlink\n"
        "- Long-term /memory and /schedule\n"
        "- Phone control (mobile-mcp), WhatsApp, Gmail/Calendar\n\n"
        "Commands: /start, /help, /memory, /schedule, /screen, /status"
        + uid_note
    )


async def cmd_memory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("Unauthorized user.")
        return
    try:
        from Brain.Memory.memory_manager import get_memory
        mm = get_memory()
        if not mm.is_available():
            await update.message.reply_text("Memory unavailable right now.")
            return
        all_mem = mm.get_all()
        if not all_mem:
            await update.message.reply_text("No long-term memories stored yet.")
            return
        text = "What I remember:\n"
        cat = ""
        for m in all_mem:
            c = m["category"].upper()
            if c != cat:
                cat = c
                text += f"\n[{c}]\n"
            text += f"  {m['key']}: {m['value']}\n"
        await update.message.reply_text(text[:4000])
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("Unauthorized user.")
        return
    try:
        from Brain.Memory.memory_manager import get_memory
        mm = get_memory()
        today = datetime.now().strftime("%Y-%m-%d")
        events = mm.get_schedule(today)
        if not events:
            await update.message.reply_text("No events scheduled for today!")
            return
        text = f"Schedule for {datetime.now().strftime('%A, %B %d')}:\n\n"
        for e in events:
            t = e.get("start_time") or "All day"
            if e.get("end_time"):
                t += f" - {e['end_time']}"
            p = f" (with {e['people']})" if e.get("people") else ""
            text += f"  {t}  {e['title']}{p}\n"
        await update.message.reply_text(text[:4000])
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


async def cmd_screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("Unauthorized user.")
        return
    await update.message.chat.send_action("upload_photo")
    try:
        from Tools.screen_vision import capture_screen_jpeg
        jpeg_bytes, _, _, w, h = capture_screen_jpeg()
        bio = io.BytesIO(jpeg_bytes)
        bio.name = "screen.jpg"
        await update.message.reply_photo(photo=bio, caption=f"Desktop screen ({w}x{h})")
    except Exception as e:
        await update.message.reply_text(f"Could not capture screen: {e}")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("Unauthorized user.")
        return
    try:
        from Brain.llm_client import active_provider_name
        from Brain.Memory.memory_manager import get_memory
        from Tools.MCP.mobile_mcp_bridge import list_connected_android_devices

        provider = active_provider_name()
        mm = get_memory()
        mem_count = len(mm.get_all()) if mm.is_available() else 0
        adb = list_connected_android_devices()
        dev_str = ", ".join(adb.get("devices") or []) or ("none connected" if adb.get("adb_installed") else "adb missing")
        locked = f"restricted ({len(ALLOWED_USER_IDS)} IDs)" if ALLOWED_USER_IDS else "unlocked (set TELEGRAM_ALLOWED_USER_IDS)"

        await update.message.reply_text(
            f"{ASSISTANT_NAME} Status:\n"
            f"- LLM Provider: {provider}\n"
            f"- Long-Term Memories: {mem_count}\n"
            f"- Android ADB Devices: {dev_str}\n"
            f"- Bot Access: {locked}"
        )
    except Exception as e:
        await update.message.reply_text(f"Status error: {e}")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Process Telegram message through BUDDHA's brain pipeline."""
    if not _is_authorized(update):
        await update.message.reply_text("Unauthorized user.")
        return
    if update.effective_chat:
        _known_chat_ids.add(update.effective_chat.id)

    user_input = (update.message.text or "").strip()
    if not user_input:
        return

    await update.message.chat.send_action("typing")
    loop = asyncio.get_running_loop()
    response = await loop.run_in_executor(None, process_through_brain, user_input)

    if response:
        if len(response) > 4000:
            for i in range(0, len(response), 4000):
                await update.message.reply_text(response[i : i + 4000])
        else:
            await update.message.reply_text(response)


async def handle_error(update, context):
    logger.error(f"Error: {context.error}")


# ============================================================================
# MAIN
# ============================================================================
def run_telegram_bot():
    """Start the Telegram bot cleanly (works in both main thread and background thread)."""
    print(f"[Telegram] Starting {ASSISTANT_NAME} Telegram bot...")
    setup_patches()

    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured. Set it in your .env file.")

    in_bg_thread = threading.current_thread() is not threading.main_thread()
    if in_bg_thread:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("memory", cmd_memory))
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("screen", cmd_screen))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(handle_error)

    print("[Telegram] Bot ready! Listening on Telegram...")
    if in_bg_thread:
        # Must pass stop_signals=None inside background threads on Python 3.12
        app.run_polling(allowed_updates=Update.ALL_TYPES, stop_signals=None)
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES)


def start_telegram_thread():
    """Start in background thread (called from Buddha.py)."""
    t = threading.Thread(target=run_telegram_bot, daemon=True, name="TelegramBot")
    t.start()
    print("[Telegram] Bot started in background")
    return t


if __name__ == "__main__":
    run_telegram_bot()

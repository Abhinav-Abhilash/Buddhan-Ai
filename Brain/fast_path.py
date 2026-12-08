"""
Deterministic Zero-LLM Fast-Path Command Matcher for BUDDHA (Stage 3).

Covers ~40 common commands (time, date, battery, volume, mute, brightness,
open/close app, screenshot, media keys, timer, lock, IP, Wi-Fi, mic,
music, weather via existing handler, system stats, stop) with polite-filler
tolerance. Returns None when unmatched so normal flows handle everything else.
"""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from Brain.intent_engine import IntentResult

_FILLER_PREFIX_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay|yo|hello)\s+)?(?:buddha\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+|just\s+|kindly\s+)?"
    r"(?:tell\s+me\s+)?(?:what(?:'s|\s+is)\s+the\s+|give\s+me\s+the\s+)?",
    re.IGNORECASE,
)

_ACTIVE_TIMERS: list[threading.Timer] = []
_TIMER_LOCK = threading.Lock()


def strip_fillers(text: str) -> str:
    t = re.sub(r"[?!]+$", "", (text or "").strip()).strip()
    cleaned = _FILLER_PREFIX_RE.sub("", t).strip()
    return cleaned if cleaned else t


def _start_countdown_timer(seconds: int, label: str = "Timer") -> str:
    sec = max(1, min(86400, int(seconds)))

    def _fire():
        msg = f"{label}: your {sec}-second timer is done!" if sec < 60 else f"{label}: your {sec // 60}-minute timer is done!"
        try:
            from notification import Alert
            Alert(msg)
        except Exception:
            pass
        try:
            from TextToSpeech.Fast_DF_TTS import speak
            speak(msg)
        except Exception:
            print(f"[Timer] {msg}")

    t = threading.Timer(sec, _fire)
    t.daemon = True
    t.start()
    with _TIMER_LOCK:
        _ACTIVE_TIMERS.append(t)

    if sec >= 3600:
        h, rem = divmod(sec, 3600)
        m = rem // 60
        return f"Timer set for {h} hour(s) and {m} minute(s)."
    if sec >= 60:
        m, s = divmod(sec, 60)
        return f"Timer set for {m} minute(s)" + (f" and {s} second(s)." if s else ".")
    return f"Timer set for {sec} second(s)."


def _get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1.0)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def try_fast_path(user_input: str) -> Optional[Dict[str, Any]]:
    """
    Attempt instant regex dispatch without any LLM call.
    Returns either:
      - {"kind": "direct", "intent": ..., "response": ...}
      - {"kind": "action", "result": IntentResult(...)}
      - None (unmatched -> fall through to existing router/LLM)
    """
    raw = (user_input or "").strip()
    if not raw:
        return None
    raw_low = raw.lower()
    # Respect multi-step / chained connectors and dry-run commands so normal router handles them
    if raw_low.startswith("dry run ") or any(sep in raw_low for sep in (" and then ", " then ", " after that ")):
        return None

    clean = strip_fillers(raw)
    cl = clean.lower().strip(" .")

    # 1-3: Time / Date / Day
    if re.fullmatch(r"(?:current\s+)?time(?:\s+now|\s+is\s+it)?", cl) or re.search(r"\bwhat\s+time\s+is\s+it\b", raw_low):
        now = datetime.now().strftime("%I:%M %p").lstrip("0")
        return {"kind": "direct", "intent": "FAST_TIME", "response": f"It's {now}."}

    if re.fullmatch(r"(?:today(?:'s)?\s+)?date(?:\s+today)?", cl) or re.search(r"\bwhat(?:'s|\s+is)\s+(?:today(?:'s)?\s+|the\s+)?date\b", raw_low):
        today = datetime.now().strftime("%A, %B %d, %Y")
        return {"kind": "direct", "intent": "FAST_DATE", "response": f"Today is {today}."}

    if re.search(r"\bwhat\s+day\s+is\s+(?:it|today)\b", raw_low) or cl == "day today":
        return {"kind": "direct", "intent": "FAST_DATE", "response": f"Today is {datetime.now().strftime('%A')}."}

    # 4-5: Battery & Power status
    if re.fullmatch(r"(?:check\s+)?(?:my\s+)?battery(?:\s+(?:level|percent|percentage|status))?", cl) or "battery percentage" in raw_low:
        try:
            import psutil
            b = psutil.sensors_battery()
            if b:
                plug = "plugged in" if b.power_plugged else "on battery"
                return {"kind": "direct", "intent": "FAST_BATTERY", "response": f"Battery is at {int(b.percent)} percent and {plug}."}
        except Exception:
            pass
        return {"kind": "direct", "intent": "FAST_BATTERY", "response": "Could not read battery status."}

    # 6-7: CPU & RAM system health
    if re.fullmatch(r"(?:cpu|processor)\s+(?:usage|status)", cl):
        import psutil
        return {"kind": "direct", "intent": "FAST_SYSTEM", "response": f"CPU usage is {psutil.cpu_percent(interval=0.2):.0f} percent."}

    if re.fullmatch(r"(?:ram|memory)\s+(?:usage|status)", cl):
        import psutil
        vm = psutil.virtual_memory()
        return {"kind": "direct", "intent": "FAST_SYSTEM", "response": f"RAM usage is {vm.percent:.0f} percent ({vm.available / (1024**3):.1f} GB free)."}

    # 8-9: Local IP & Connectivity
    if re.fullmatch(r"(?:my\s+|local\s+)?ip(?:\s+address)?", cl) or re.search(r"\bwhat(?:'s|\s+is)\s+my\s+(?:local\s+)?ip\b", raw_low):
        return {"kind": "direct", "intent": "FAST_IP", "response": f"Your local IP address is {_get_local_ip()}."}

    if cl in ("am i online", "check internet", "internet status", "check connection"):
        try:
            socket.create_connection(("1.1.1.1", 53), timeout=1.5).close()
            return {"kind": "direct", "intent": "FAST_NET", "response": "Yes, you are connected to the internet."}
        except Exception:
            return {"kind": "direct", "intent": "FAST_NET", "response": "No internet connection detected right now."}

    # 10-13: Volume & Mute
    if re.fullmatch(r"(?:turn\s+)?(?:volume\s+up|increase\s+(?:the\s+)?volume|louder)", cl):
        return {"kind": "action", "result": IntentResult("SYSTEM_CONTROL", 1.0, "volume_control", {"action": "up"}, None, "fast_path")}

    if re.fullmatch(r"(?:turn\s+)?(?:volume\s+down|decrease\s+(?:the\s+)?volume|lower\s+(?:the\s+)?volume|quieter)", cl):
        return {"kind": "action", "result": IntentResult("SYSTEM_CONTROL", 1.0, "volume_control", {"action": "down"}, None, "fast_path")}

    if cl in ("mute", "mute volume", "mute audio", "mute sound", "mute speakers"):
        return {"kind": "action", "result": IntentResult("SYSTEM_CONTROL", 1.0, "volume_control", {"action": "mute"}, None, "fast_path")}

    if cl in ("unmute", "unmute volume", "unmute audio", "unmute sound", "unmute speakers"):
        return {"kind": "action", "result": IntentResult("SYSTEM_CONTROL", 1.0, "volume_control", {"action": "unmute"}, None, "fast_path")}

    # 14-16: Brightness
    m_br_set = re.match(r"^(?:set\s+)?brightness\s+(?:to\s+)?(\d{1,3})\s*%?$", cl)
    if m_br_set:
        level = max(0, min(100, int(m_br_set.group(1))))
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_BRIGHTNESS", "response": get_laptop_controller().execute("brightness", action="set", level=level)}

    if cl in ("brightness up", "increase brightness", "brighter", "screen brighter"):
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_BRIGHTNESS", "response": get_laptop_controller().execute("brightness", action="up")}

    if cl in ("brightness down", "decrease brightness", "dim screen", "dimmer"):
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_BRIGHTNESS", "response": get_laptop_controller().execute("brightness", action="down")}

    # 17: Screenshot
    if cl in ("take screenshot", "take a screenshot", "screenshot", "capture screen"):
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_SCREENSHOT", "response": get_laptop_controller().execute("screenshot")}

    # 18: Lock screen
    if cl in ("lock screen", "lock my screen", "lock laptop", "lock pc", "lock computer", "lock windows"):
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_LOCK", "response": get_laptop_controller().execute("lock")}

    # 19-20: Wi-Fi
    if cl in ("wifi status", "check wifi", "wi-fi status"):
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_WIFI", "response": get_laptop_controller().execute("wifi", action="status")}

    if cl in ("turn on wifi", "enable wifi", "wifi on"):
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_WIFI", "response": get_laptop_controller().execute("wifi", action="on")}

    if cl in ("turn off wifi", "disable wifi", "wifi off"):
        from Laptop_Controls.controller import get_laptop_controller
        return {"kind": "direct", "intent": "FAST_WIFI", "response": get_laptop_controller().execute("wifi", action="off")}

    # 21-22: Mic mute/unmute
    if cl in ("mute mic", "mute my mic", "mute microphone"):
        return {"kind": "action", "result": IntentResult("SYSTEM_CONTROL", 1.0, "mic_control", {"action": "mute", "target_app": "auto"}, None, "fast_path")}

    if cl in ("unmute mic", "unmute my mic", "unmute microphone"):
        return {"kind": "action", "result": IntentResult("SYSTEM_CONTROL", 1.0, "mic_control", {"action": "unmute", "target_app": "auto"}, None, "fast_path")}

    # 23-24: Media keys (system-wide)
    if cl in ("media play", "media pause", "media play pause", "play pause"):
        import pyautogui as gui
        gui.press("playpause")
        return {"kind": "direct", "intent": "FAST_MEDIA", "response": "Toggled media playback."}

    if cl in ("media next", "next media track"):
        import pyautogui as gui
        gui.press("nexttrack")
        return {"kind": "direct", "intent": "FAST_MEDIA", "response": "Skipped to next media track."}

    if cl in ("media previous", "previous track", "previous song"):
        import pyautogui as gui
        gui.press("prevtrack")
        return {"kind": "direct", "intent": "FAST_MEDIA", "response": "Returned to previous track."}

    # 25: Countdown Timer ("set a timer for 5 minutes", "timer 30 seconds")
    m_timer = re.match(
        r"^(?:set\s+(?:a\s+)?)?timer\s+(?:for\s+)?(\d+)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b(?:\s+(?:for|called)\s+(.+))?$",
        cl,
    )
    if m_timer:
        val = int(m_timer.group(1))
        unit = m_timer.group(2)[0]
        mult = 3600 if unit == "h" else (60 if unit == "m" else 1)
        label = (m_timer.group(3) or "Timer").strip()
        return {"kind": "direct", "intent": "FAST_TIMER", "response": _start_countdown_timer(val * mult, label)}

    # 26-29: Open Website / Open App / Close App / Close Window
    if cl in ("close window", "close this window", "close active window"):
        return {"kind": "action", "result": IntentResult("SYSTEM_CONTROL", 1.0, "close_window", {}, None, "fast_path")}

    m_close_app = re.match(r"^(?:close|quit|exit|kill)\s+([a-z0-9 ._+-]{2,32})$", cl)
    if m_close_app and m_close_app.group(1) not in ("window", "tab", "this", "it"):
        app = m_close_app.group(1).strip()
        return {"kind": "action", "result": IntentResult("CLOSE_APP", 1.0, "close_app", {"app_name": app}, None, "fast_path")}

    if cl in ("open gemini", "open gemini app", "launch gemini", "start gemini", "open google gemini"):
        return {"kind": "action", "result": IntentResult("FIND_CLAUDE", 1.0, "find_gemini", {"original_query": ""}, None, "fast_path")}

    m_open = re.match(r"^(?:open|launch|start)\s+([a-z0-9 ._+-]{2,35})$", cl)
    if m_open:
        target = m_open.group(1).strip()
        try:
            from DATA.web_data import websites
            if target in websites:
                return {"kind": "action", "result": IntentResult("OPEN_WEB", 1.0, "open_web", {"site_name": target}, None, "fast_path")}
        except Exception:
            pass
        return {"kind": "action", "result": IntentResult("OPEN_APP", 1.0, "open_app", {"app_name": target}, None, "fast_path")}

    # 30-31: Play music directly ("play <song>" / "play <song> on youtube")
    m_play_yt = re.match(r"^play\s+(.+?)\s+on\s+(?:youtube|yt)$", cl)
    if m_play_yt:
        return {"kind": "action", "result": IntentResult("PLAY_MEDIA", 1.0, "play_music_youtube", {"query": m_play_yt.group(1).strip()}, None, "fast_path")}

    m_play = re.match(r"^play\s+(.+?)(?:\s+on\s+spotify)?$", cl)
    if m_play and m_play.group(1).strip() not in ("next song", "pause"):
        song = m_play.group(1).strip()
        return {"kind": "action", "result": IntentResult("PLAY_MEDIA", 1.0, "play_music_spotify", {"title": song}, None, "fast_path")}

    # 32-34: Weather via EXISTING handler
    m_weather = re.match(r"^(?:weather|forecast)(?:\s+(?:in|for|at)\s+(.+))?$", cl)
    if m_weather or cl in ("how is the weather", "what is the weather", "weather today", "check weather"):
        loc = m_weather.group(1).strip() if (m_weather and m_weather.group(1)) else None
        return {"kind": "action", "result": IntentResult("QUERY_WEATHER", 1.0, "get_weather", {"location": loc}, None, "fast_path")}

    # 35-36: Check Email / Calendar unread
    if cl in ("check my email", "check email", "check unread emails", "unread emails", "check inbox"):
        return {"kind": "action", "result": IntentResult("GOOGLE_GMAIL", 1.0, "gmail_check_unread", {"limit": 5}, None, "fast_path")}

    if cl in ("check calendar", "today's schedule", "my schedule", "what is on my calendar", "calendar today"):
        return {"kind": "action", "result": IntentResult("GOOGLE_CALENDAR", 1.0, "calendar_today", {}, None, "fast_path")}

    # 37: Clear safety taint
    if cl in ("clear taint", "reset safety", "reset taint"):
        from Brain.policy import get_policy_state
        get_policy_state().clear_turn_taint()
        return {"kind": "direct", "intent": "FAST_SAFETY", "response": "Cleared task taint state."}

    return None

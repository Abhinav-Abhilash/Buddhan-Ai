"""
Screen Vision & Visual UI Localization for BUDDHA.

Uses mss + Pillow + active window metadata + cloud multimodal vision (Gemini)
to answer questions about the user's current screen or active video, and to
locate on-screen UI elements by visual bounding box when needed.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
from typing import Any, Dict, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Brain.llm_client import analyze_image, has_cloud_provider
from Tools.Simple_Automations.active_window import get_active_window_info
from buddha_config import ADDRESS_AS, ASSISTANT_NAME


def capture_screen_jpeg(max_width: int = 1600, quality: int = 80) -> Tuple[bytes, int, int, int, int]:
    """
    Capture primary monitor as compressed JPEG bytes.

    Returns:
        (jpeg_bytes, monitor_left, monitor_top, screen_w, screen_h)
    """
    from PIL import Image, ImageGrab

    img = None
    mon = {"left": 0, "top": 0}
    try:
        import mss
        with mss.mss() as sct:
            m = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            mon = {"left": int(m["left"]), "top": int(m["top"])}
            shot = sct.grab(m)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception:
        img = ImageGrab.grab()

    orig_w, orig_h = img.size
    if orig_w > max_width:
        ratio = max_width / float(orig_w)
        img = img.resize((max_width, max(1, int(orig_h * ratio))), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue(), int(mon["left"]), int(mon["top"]), int(orig_w), int(orig_h)


def capture_region_jpeg(
    left: int,
    top: int,
    width: int,
    height: int,
    quality: int = 88,
) -> Optional[Tuple[bytes, int, int, int, int]]:
    """Capture a specific screen rectangle as JPEG bytes."""
    from PIL import Image, ImageGrab

    w = max(16, int(width))
    h = max(16, int(height))
    l = int(left)
    t = int(top)

    try:
        import mss
        with mss.mss() as sct:
            shot = sct.grab({"left": l, "top": t, "width": w, "height": h})
            img = Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception:
        try:
            img = ImageGrab.grab(bbox=(l, t, l + w, t + h), all_screens=True)
        except Exception:
            return None

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue(), l, t, w, h


def locate_target_in_region(
    left: int,
    top: int,
    width: int,
    height: int,
    prompt_question: str,
) -> Optional[Dict[str, Any]]:
    """
    Ask cloud multimodal vision to locate a UI icon/button strictly within a region.
    Returns pixel coordinates + parsed metadata dict or None.
    """
    if not has_cloud_provider():
        return None

    cap = capture_region_jpeg(left, top, width, height)
    if not cap:
        return None
    jpeg_bytes, rl, rt, rw, rh = cap

    system = (
        "You inspect cropped app UI screenshots and return strict JSON only: "
        '{"found": true/false, "label": "<button>", "is_active": <bool or null>, '
        '"box_2d": [ymin, xmin, ymax, xmax]} where box_2d is normalized 0..1000 inside this cropped image.'
    )
    resp = analyze_image(prompt_question, jpeg_bytes, system=system, image_mime="image/jpeg", json_mode=True, max_tokens=220)
    if resp.error or not resp.content:
        return None

    m = re.search(r"\{.*\}", resp.content, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None

    if not data.get("found"):
        return {"found": False, "is_active": data.get("is_active"), "raw": data}

    box = data.get("box_2d")
    if not isinstance(box, list) or len(box) != 4:
        return None

    ymin, xmin, ymax, xmax = [max(0.0, min(1000.0, float(v))) for v in box]
    px_left = int(rl + (xmin / 1000.0) * rw)
    px_top = int(rt + (ymin / 1000.0) * rh)
    px_right = int(rl + (xmax / 1000.0) * rw)
    px_bottom = int(rt + (ymax / 1000.0) * rh)
    bw = max(12, px_right - px_left)
    bh = max(12, px_bottom - px_top)

    return {
        "found": True,
        "x": px_left,
        "y": px_top,
        "width": bw,
        "height": bh,
        "cx": px_left + bw // 2,
        "cy": px_top + bh // 2,
        "label": str(data.get("label") or ""),
        "is_active": data.get("is_active"),
    }


def analyze_current_screen(question: str = "What is on my screen right now?") -> str:
    """Describe what is currently visible on the user's screen or active video."""
    win = get_active_window_info()
    ctx = (
        f"Active window title: {win.get('title', 'Unknown')}\n"
        f"App: {win.get('app_name', 'Unknown')}\n"
        f"Browser site hint: {win.get('url_hint', '')}"
    )

    if not has_cloud_provider():
        return (
            f"{ADDRESS_AS}, screen vision needs a cloud vision API key such as GEMINI_API_KEY in .env. "
            f"Right now your active window is {win.get('app_name', 'Unknown')}: {win.get('title', '')[:80]}."
        )

    try:
        jpeg_bytes, _, _, _, _ = capture_screen_jpeg()
    except Exception as exc:
        return f"I couldn't capture the screen right now, {ADDRESS_AS}: {exc}"

    system = (
        f"You are {ASSISTANT_NAME}, a helpful voice assistant. "
        f"Look carefully at the screenshot and the active window metadata. "
        f"Answer the user's question directly and concisely in 1-3 spoken sentences (no markdown bullets)."
    )
    prompt = f"{ctx}\n\nUser question: {question or 'What is on my screen?'}"

    resp = analyze_image(prompt, jpeg_bytes, system=system, image_mime="image/jpeg", max_tokens=300)
    if resp.error or not resp.content:
        return f"I had trouble analyzing the screen, {ADDRESS_AS}. ({resp.error or 'empty response'})"
    return resp.content.strip()


def locate_ui_target_visually(query: str) -> Optional[Dict[str, Any]]:
    """
    Use multimodal vision to find a UI control's approximate bounding box on screen.

    Returns dict with keys: x, y, width, height, label, instruction (pixel coordinates), or None.
    """
    if not has_cloud_provider():
        return None

    try:
        jpeg_bytes, mon_left, mon_top, screen_w, screen_h = capture_screen_jpeg()
    except Exception:
        return None

    win = get_active_window_info()
    system = (
        "You locate UI controls on desktop screenshots. Return strict JSON only with keys: "
        '{"found": true/false, "label": "<button or tab name>", '
        '"instruction": "<short 1-sentence guidance telling the user how to do it>", '
        '"box_2d": [ymin, xmin, ymax, xmax]} where coordinates are normalized 0..1000.'
    )
    prompt = (
        f"Active window: {win.get('app_name', '')} - {win.get('title', '')}\n"
        f"Find the UI element relevant to: {query}"
    )

    resp = analyze_image(
        prompt,
        jpeg_bytes,
        system=system,
        image_mime="image/jpeg",
        json_mode=True,
        max_tokens=250,
    )
    if resp.error or not resp.content:
        return None

    text = resp.content.strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None

    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None

    if not data.get("found"):
        return None
    box = data.get("box_2d")
    if not isinstance(box, list) or len(box) != 4:
        return None

    ymin, xmin, ymax, xmax = [max(0.0, min(1000.0, float(v))) for v in box]
    left = int(mon_left + (xmin / 1000.0) * screen_w)
    top = int(mon_top + (ymin / 1000.0) * screen_h)
    right = int(mon_left + (xmax / 1000.0) * screen_w)
    bottom = int(mon_top + (ymax / 1000.0) * screen_h)
    width = max(24, right - left)
    height = max(20, bottom - top)

    return {
        "x": left,
        "y": top,
        "width": width,
        "height": height,
        "label": str(data.get("label") or query),
        "instruction": str(data.get("instruction") or f"Click {data.get('label') or 'here'}."),
        "source": "vision",
    }

"""
Spotify Desktop Playback Automation using Deep Links + Windows UI Automation
+ Cropped Window Vision + Spotify Green Button Pixel Detection.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.parse
import webbrowser
from typing import Optional, Tuple

import psutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

try:
    import pyautogui as ui
except ImportError:
    ui = None


def is_spotify_running() -> bool:
    """Check if Spotify process is running."""
    try:
        for proc in psutil.process_iter(["name"]):
            if proc.info["name"] and "spotify.exe" in proc.info["name"].lower():
                return True
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        pass
    return False


def _launch_spotify_uri(uri: str) -> bool:
    """Open a spotify: protocol URI directly via Windows shell."""
    try:
        os.startfile(uri)
        return True
    except Exception:
        return False


def _get_window_rect(hwnd: Optional[int]) -> Tuple[int, int, int, int]:
    try:
        if hwnd:
            import win32gui
            return win32gui.GetWindowRect(hwnd)
    except Exception:
        pass
    return (0, 0, 1920, 1080)


def _click_search_result_play_uia(song_name: str, hwnd: Optional[int]) -> bool:
    """
    Deep UIA search inside Spotify's main content pane (skipping left sidebar
    and bottom transport bar) for the Play button on the Top Result / first song.
    """
    try:
        from Tools.desktop_uia import click_uia_control, snapshot_window_controls
    except Exception:
        return False

    win_l, win_t, win_r, win_b = _get_window_rect(hwnd)
    song_words = [w.lower() for w in song_name.split() if len(w) >= 3]

    snap = snapshot_window_controls(app_hint="spotify", max_depth=22, max_items=750, focus=False)
    controls = snap.get("controls", [])

    candidates = []
    for c in controls:
        if c.get("type") not in ("Button", "ToggleButton", "SplitButton"):
            continue
        cname = (c.get("name") or "").strip().lower()
        if "play" not in cname or "pause" in cname:
            continue
        # Exclude bottom transport bar and narrow left sidebar navigation
        if c["y"] >= win_b - 135 or c["x"] < win_l + 180:
            continue
        if any(bad in cname for bad in ("player", "autoplay", "queue", "lyrics", "connect to a device")):
            continue
        score = 1
        if any(w in cname for w in song_words):
            score += 5
        if "top result" in cname or cname == "play":
            score += 3
        candidates.append((score, c))

    if not candidates:
        return False

    candidates.sort(key=lambda item: (-item[0], item[1]["y"], item[1]["x"]))
    chosen = candidates[0][1]
    if ui is not None:
        cx = chosen["x"] + chosen["width"] // 2
        cy = chosen["y"] + chosen["height"] // 2
        ui.click(cx, cy)
        print(f"[Spotify] UIA clicked '{chosen['name']}' at ({cx}, {cy})")
        return True
    res = click_uia_control([chosen["name"]], app_hint="spotify", focus=False)
    return bool(res.get("success"))


def _click_search_result_vision(song_name: str, hwnd: Optional[int]) -> bool:
    """
    Crop Spotify's search results area (hovering Top Result card first so Spotify
    reveals the green Play button if hover-only), then click via Gemini Vision.
    """
    win_l, win_t, win_r, win_b = _get_window_rect(hwnd)
    win_w = max(400, win_r - win_l)
    win_h = max(300, win_b - win_t)

    # Hover over Top Result card briefly (modern Spotify Desktop often reveals the green Play button on hover)
    if ui is not None:
        hover_x = win_l + int(win_w * 0.30)
        hover_y = win_t + int(win_h * 0.32)
        ui.moveTo(hover_x, hover_y)
        time.sleep(0.25)

    try:
        from Tools.screen_vision import locate_target_in_region
    except Exception:
        return False

    crop_l = win_l + int(win_w * 0.14)
    crop_t = win_t + 65
    crop_w = max(260, win_r - crop_l - 20)
    crop_h = max(200, win_b - crop_t - 125)

    q = (
        f"In this Spotify search results crop for '{song_name}', locate the green circular Play button "
        f"on the Top Result card (or if no green Play button is visible, locate the first song row matching '{song_name}' in Songs). "
        f"Put label='play_button' if clicking the green circular Play button, or label='song_row' if clicking a song list row."
    )
    loc = locate_target_in_region(crop_l, crop_t, crop_w, crop_h, q)
    if loc and loc.get("found") and ui is not None:
        cx, cy = loc["cx"], loc["cy"]
        lbl = (loc.get("label") or "").lower()
        if "row" in lbl:
            ui.doubleClick(cx, cy)
            print(f"[Spotify] Vision double-clicked song row at ({cx}, {cy})")
        else:
            ui.click(cx, cy)
            print(f"[Spotify] Vision clicked Play button at ({cx}, {cy})")
        return True
    return False


def _click_spotify_green_play_pixel(hwnd: Optional[int]) -> bool:
    """
    Fast offline pixel fallback: detect the bright Spotify-green (#1ED760 / #1DB954)
    circular Play button inside the upper-left search results region and click it.
    """
    if ui is None:
        return False

    win_l, win_t, win_r, win_b = _get_window_rect(hwnd)
    win_w = max(400, win_r - win_l)
    win_h = max(300, win_b - win_t)

    # Search in main results top half (exclude left sidebar and bottom player bar)
    crop_l = win_l + int(win_w * 0.16)
    crop_t = win_t + 110
    crop_w = max(200, int(win_w * 0.55))
    crop_h = max(180, int(win_h * 0.50))

    try:
        import mss
        from PIL import Image
        with mss.mss() as sct:
            shot = sct.grab({"left": crop_l, "top": crop_t, "width": crop_w, "height": crop_h})
            img = Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception:
        return False

    # Sample every 3 pixels for bright Spotify green button pixels
    px = img.load()
    green_pts = []
    for yy in range(0, crop_h, 3):
        for xx in range(0, crop_w, 3):
            r, g, b = px[xx, yy]
            if r < 95 and g > 175 and 45 <= b <= 145 and (g - r) > 95 and (g - b) > 50:
                green_pts.append((xx, yy))

    if len(green_pts) < 12:
        return False

    # Cluster nearby green pixels into 48px buckets to ignore tiny icons/badges
    buckets = {}
    for xx, yy in green_pts:
        key = (xx // 48, yy // 48)
        buckets.setdefault(key, []).append((xx, yy))

    best_cluster = max(buckets.values(), key=len)
    if len(best_cluster) < 12:
        return False

    avg_x = sum(p[0] for p in best_cluster) // len(best_cluster)
    avg_y = sum(p[1] for p in best_cluster) // len(best_cluster)
    click_x = crop_l + avg_x
    click_y = crop_t + avg_y
    ui.click(click_x, click_y)
    print(f"[Spotify] Green-button pixel clicked at ({click_x}, {click_y})")
    return True


def play_music_on_spotify(song_name: str) -> str:
    """Open Spotify, search for song_name, and reliably click Play on the top result."""
    song_name = (song_name or "").strip()
    if not song_name:
        return "No song name provided."

    was_running = is_spotify_running()
    print(f"[Spotify] Running status: {was_running}")

    encoded = urllib.parse.quote(song_name)
    uri_ok = _launch_spotify_uri(f"spotify:search:{encoded}")

    if not uri_ok:
        if ui is None:
            webbrowser.open(f"https://open.spotify.com/search/{encoded}")
            return f"Opened Spotify web search for '{song_name}'."
        ui.press("win")
        time.sleep(0.25)
        ui.write("spotify", interval=0.02)
        time.sleep(0.3)
        ui.press("enter")

    hwnd = None
    try:
        from Tools.desktop_uia import find_hwnd_for_app, focus_hwnd
        deadline = time.time() + (12 if not was_running else 5)
        while time.time() < deadline:
            hwnd = find_hwnd_for_app("spotify")
            if hwnd:
                focus_hwnd(hwnd)
                break
            time.sleep(0.25)
    except Exception:
        pass

    # Wait for Spotify search page results to load cleanly
    time.sleep(4.5 if not was_running else 2.2)

    if not was_running and ui is not None:
        # Cold launch sometimes drops initial deep-link route; re-trigger search URI once focused
        _launch_spotify_uri(f"spotify:search:{encoded}")
        time.sleep(2.2)

    # Re-focus before inspecting/clicking
    try:
        from Tools.desktop_uia import find_hwnd_for_app, focus_hwnd
        hwnd = find_hwnd_for_app("spotify") or hwnd
        if hwnd:
            focus_hwnd(hwnd)
            time.sleep(0.2)
    except Exception:
        pass

    # Stage 1: Deep UIA search
    if _click_search_result_play_uia(song_name, hwnd):
        return f"Playing '{song_name}' on Spotify."

    # Stage 2: Cropped Search-Results Vision click (hovers Top Result + clicks Play / double-clicks row)
    if _click_search_result_vision(song_name, hwnd):
        return f"Playing '{song_name}' on Spotify."

    # Stage 3: Offline Spotify-Green circular Play button pixel detector
    if _click_spotify_green_play_pixel(hwnd):
        return f"Playing '{song_name}' on Spotify."

    return f"Searched '{song_name}' in Spotify, but couldn't click the Play button automatically."


if __name__ == "__main__":
    while True:
        x = input("Song name: ")
        if x.strip():
            print(play_music_on_spotify(x.strip()))

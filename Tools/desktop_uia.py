"""
Windows UI Automation (UIA) + System Microphone Controller for BUDDHA.

Primary desktop control engine:
- Inspects live accessibility trees (buttons, toggles, menu items, search boxes)
  across Win32, UWP, Chromium/Electron apps (Spotify, Discord, VS Code, browsers).
- Reads button state (e.g. Mute vs Unmuted) and exact screen bounding boxes
  for clicking/invoking or rendering PyQt6 visual guidance overlays.
- Provides universal Windows Capture Microphone mute/unmute via pycaw when
  target apps are minimized or do not expose UIA controls.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import psutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from buddha_config import ADDRESS_AS

try:
    import uiautomation as auto
    UIA_AVAILABLE = True
except ImportError:
    auto = None
    UIA_AVAILABLE = False

try:
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

try:
    import win32con
    import win32gui
    import win32process
    WIN32_AVAILABLE = True
except ImportError:
    WIN32_AVAILABLE = False


INTERACTIVE_CONTROL_TYPES = {
    "ButtonControl",
    "MenuItemControl",
    "TabItemControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "HyperlinkControl",
    "SplitButtonControl",
    "EditControl",
    "ComboBoxControl",
    "ListItemControl",
}


def find_hwnd_for_app(app_hint: Optional[str] = None) -> Optional[int]:
    """Find the main visible top-level HWND matching app_hint, preferring largest real window."""
    if not WIN32_AVAILABLE:
        return None
    if not app_hint:
        hwnd = win32gui.GetForegroundWindow()
        return hwnd if hwnd else None

    needle = app_hint.lower().strip()
    matches: List[Tuple[int, int, int]] = []

    def _visit(hwnd: int, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd) or ""
        if not title:
            return True
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            area = max(0, r - l) * max(0, b - t)
            w, h = (r - l), (b - t)
        except Exception:
            area, w, h = 0, 0, 0

        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = psutil.Process(pid).name().lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            proc_name = ""

        # Skip tiny overlay/webview helper processes (e.g. SpotifyXboxGamebarWebView)
        if "webview" in proc_name or "updater" in title.lower():
            return True

        score = 0
        if needle == proc_name.replace(".exe", ""):
            score = 3
        elif needle in proc_name:
            score = 2
        elif needle in title.lower():
            score = 1
        if score > 0:
            size_ok = 1 if (w >= 260 and h >= 180) else 0
            matches.append((size_ok, score, area, hwnd))
        return True

    win32gui.EnumWindows(_visit, None)
    if not matches:
        return None
    matches.sort(key=lambda item: (-item[0], -item[1], -item[2]))
    return matches[0][3]


def focus_hwnd(hwnd: int) -> bool:
    """Restore and bring hwnd to foreground reliably using AttachThreadInput."""
    if not WIN32_AVAILABLE or not hwnd:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)

        fg = win32gui.GetForegroundWindow()
        if fg == hwnd:
            return True

        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        cur_tid = kernel32.GetCurrentThreadId()

        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid:
                attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
            user32.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)

        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        try:
            win32gui.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False


def _rect_dict(ctrl: Any) -> Optional[Dict[str, int]]:
    try:
        r = ctrl.BoundingRectangle
        w = int(r.right - r.left)
        h = int(r.bottom - r.top)
        if w <= 2 or h <= 2:
            return None
        return {
            "x": int(r.left),
            "y": int(r.top),
            "width": w,
            "height": h,
        }
    except Exception:
        return None


def _get_toggle_state(ctrl: Any) -> Optional[int]:
    try:
        pattern = ctrl.GetTogglePattern()
        if pattern:
            return int(pattern.ToggleState)
    except Exception:
        pass
    return None


def snapshot_window_controls(
    app_hint: Optional[str] = None,
    max_depth: int = 8,
    max_items: int = 160,
    focus: bool = False,
) -> Dict[str, Any]:
    """Inspect interactive UI controls in the target or foreground window."""
    if not UIA_AVAILABLE:
        return {"window_title": "", "controls": [], "error": "uiautomation unavailable"}

    hwnd = find_hwnd_for_app(app_hint)
    if focus and hwnd:
        focus_hwnd(hwnd)
        time.sleep(0.25)

    items: List[Dict[str, Any]] = []
    window_title = ""

    with auto.UIAutomationInitializerInThread():
        try:
            root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if not root:
                return {"window_title": "", "controls": [], "error": "No active window handle"}
            window_title = getattr(root, "Name", "") or (win32gui.GetWindowText(hwnd) if (WIN32_AVAILABLE and hwnd) else "")

            queue: List[Tuple[Any, int]] = [(root, 0)]
            while queue and len(items) < max_items:
                ctrl, depth = queue.pop(0)
                if depth > max_depth:
                    continue

                ctype = getattr(ctrl, "ControlTypeName", "")
                name = (getattr(ctrl, "Name", "") or "").strip()
                aid = (getattr(ctrl, "AutomationId", "") or "").strip()
                offscreen = bool(getattr(ctrl, "IsOffscreen", False))
                enabled = bool(getattr(ctrl, "IsEnabled", True))

                if (
                    depth > 0
                    and ctype in INTERACTIVE_CONTROL_TYPES
                    and not offscreen
                    and enabled
                    and (name or aid)
                ):
                    rect = _rect_dict(ctrl)
                    if rect:
                        items.append({
                            "index": len(items),
                            "name": name[:120],
                            "type": ctype.replace("Control", ""),
                            "automation_id": aid[:80],
                            "toggle_state": _get_toggle_state(ctrl),
                            **rect,
                        })

                try:
                    for child in ctrl.GetChildren():
                        queue.append((child, depth + 1))
                except Exception:
                    continue
        except Exception as exc:
            return {"window_title": window_title, "controls": items, "error": str(exc)}

    return {"window_title": window_title, "hwnd": hwnd, "controls": items}


def click_uia_control(
    name_patterns: List[str],
    app_hint: Optional[str] = None,
    control_types: Optional[List[str]] = None,
    focus: bool = True,
    max_depth: int = 10,
) -> Dict[str, Any]:
    """Find the best matching UIA control by name/automation_id and invoke or click it."""
    if not UIA_AVAILABLE:
        return {"success": False, "error": "uiautomation not installed"}

    hwnd = find_hwnd_for_app(app_hint)
    if focus and hwnd:
        focus_hwnd(hwnd)
        time.sleep(0.25)

    needles = [p.lower().strip() for p in name_patterns if p and p.strip()]
    allowed_types = {ct if ct.endswith("Control") else f"{ct}Control" for ct in (control_types or [])}

    with auto.UIAutomationInitializerInThread():
        try:
            root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if not root:
                return {"success": False, "error": "Target window not found"}

            best_ctrl = None
            best_score = -1
            best_rect = None
            best_name = ""

            queue: List[Tuple[Any, int]] = [(root, 0)]
            visited = 0
            while queue and visited < 500:
                ctrl, depth = queue.pop(0)
                visited += 1
                if depth > max_depth:
                    continue

                ctype = getattr(ctrl, "ControlTypeName", "")
                name = (getattr(ctrl, "Name", "") or "").strip()
                aid = (getattr(ctrl, "AutomationId", "") or "").strip()
                offscreen = bool(getattr(ctrl, "IsOffscreen", False))
                enabled = bool(getattr(ctrl, "IsEnabled", True))

                if depth > 0 and enabled and not offscreen and (name or aid):
                    if not allowed_types or ctype in allowed_types:
                        nl = name.lower()
                        al = aid.lower()
                        score = 0
                        for idx, needle in enumerate(needles):
                            weight = max(1, len(needles) - idx)
                            if nl == needle or al == needle:
                                score = max(score, 100 * weight)
                            elif nl.startswith(needle) or al.startswith(needle):
                                score = max(score, 60 * weight)
                            elif needle in nl or needle in al:
                                score = max(score, 30 * weight)
                        if score > best_score:
                            rect = _rect_dict(ctrl)
                            if rect:
                                best_score = score
                                best_ctrl = ctrl
                                best_rect = rect
                                best_name = name or aid

                try:
                    for child in ctrl.GetChildren():
                        queue.append((child, depth + 1))
                except Exception:
                    continue

            if not best_ctrl or best_score <= 0:
                return {"success": False, "error": f"Control matching {name_patterns} not found"}

            # Try InvokePattern or TogglePattern before synthetic click
            clicked_via = "click"
            try:
                inv = best_ctrl.GetInvokePattern()
                if inv:
                    inv.Invoke()
                    clicked_via = "invoke_pattern"
            except Exception:
                clicked_via = "click"

            if clicked_via == "click":
                try:
                    tog = best_ctrl.GetTogglePattern()
                    if tog:
                        tog.Toggle()
                        clicked_via = "toggle_pattern"
                except Exception:
                    pass

            if clicked_via == "click":
                best_ctrl.Click(simulateMove=False)

            return {
                "success": True,
                "name": best_name,
                "method": clicked_via,
                "rect": best_rect,
            }
        except Exception as exc:
            return {"success": False, "error": str(exc)}


def guide_or_locate_control(query: str, app_hint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Locate a UI control for visual guidance ('how do I export this?') or clicking.
    Tries Windows UI Automation first (exact coordinates), then falls back to Gemini Vision.
    """
    from Brain.llm_client import generate as llm_generate, has_cloud_provider

    snap = snapshot_window_controls(app_hint=app_hint, max_depth=8, max_items=120, focus=bool(app_hint))
    controls = snap.get("controls", [])
    win_title = snap.get("window_title", "")

    if controls and has_cloud_provider():
        compact = [
            {
                "id": c["index"],
                "name": c["name"],
                "type": c["type"],
                "aid": c["automation_id"],
            }
            for c in controls[:90]
        ]
        prompt = (
            f"Window: {win_title}\n"
            f"User question: {query}\n"
            f"Visible UIA controls: {json.dumps(compact, ensure_ascii=True)}\n\n"
            'Return strict JSON: {"matched_id": <int or null>, "label": "<control name>", '
            '"instruction": "<concise 1-sentence guidance telling user what to click or shortcut>"}'
        )
        resp = llm_generate(prompt, json_mode=True, temperature=0.1, max_tokens=200, thinking=False)
        if not resp.error and resp.content:
            m = re.search(r"\{.*\}", resp.content, re.DOTALL)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                    mid = parsed.get("matched_id")
                    if isinstance(mid, int) and 0 <= mid < len(controls):
                        c = controls[mid]
                        return {
                            "x": c["x"],
                            "y": c["y"],
                            "width": c["width"],
                            "height": c["height"],
                            "label": parsed.get("label") or c["name"],
                            "instruction": parsed.get("instruction") or f"Click {c['name']}.",
                            "source": "uia",
                        }
                except Exception:
                    pass

    # Fallback: keyword match inside UIA controls without LLM
    q_words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 3]
    for c in controls:
        cname = f"{c['name']} {c['automation_id']}".lower()
        if any(w in cname for w in q_words):
            return {
                "x": c["x"],
                "y": c["y"],
                "width": c["width"],
                "height": c["height"],
                "label": c["name"],
                "instruction": f"Click {c['name']}.",
                "source": "uia_keyword",
            }

    # Final fallback: Vision bounding-box detection (useful when Electron/Premiere hides UIA controls)
    from Tools.screen_vision import locate_ui_target_visually
    return locate_ui_target_visually(query)


# ============================================================================
# WINDOWS SYSTEM MICROPHONE + DISCORD VC CONTROLS
# ============================================================================

def _set_system_microphone_mute(mute: Optional[bool]) -> Dict[str, Any]:
    """
    Mute, unmute, or toggle the Windows default capture microphone via pycaw.
    If mute is None, toggles the current state.
    """
    try:
        from ctypes import POINTER, cast
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        import comtypes

        comtypes.CoInitialize()
        mic = iface = vol = None
        try:
            mic = AudioUtilities.GetMicrophone()
            if not mic:
                return {"success": False, "message": "No active Windows microphone device found."}
            iface = mic.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            vol = cast(iface, POINTER(IAudioEndpointVolume))
            current_muted = bool(vol.GetMute())
            target_state = (not current_muted) if mute is None else bool(mute)
            vol.SetMute(1 if target_state else 0, None)
            state_word = "muted" if target_state else "unmuted"
            return {
                "success": True,
                "muted": target_state,
                "source": "windows_pycaw",
                "message": f"Microphone {state_word}.",
            }
        finally:
            vol = None
            iface = None
            mic = None
            comtypes.CoUninitialize()
    except Exception as exc:
        return {"success": False, "message": f"System mic control error: {exc}"}


def _is_process_running(names: List[str]) -> bool:
    targets = {n.lower() for n in names}
    try:
        for proc in psutil.process_iter(["name"]):
            pname = (proc.info.get("name") or "").lower()
            if pname in targets:
                return True
    except Exception:
        pass
    return False


def control_discord_vc(action: str = "mute") -> Dict[str, Any]:
    """
    Control Discord VC state (mute, unmute, toggle_mute, deafen, undeafen, disconnect).
    Strategy:
    1. Focus the main Discord window.
    2. Deep UIA inspection biased toward Discord's bottom-left voice controls.
    3. Cropped bottom-left Gemini Vision inspection (reads muted red-slash state + exact icon coords).
    4. Built-in focused Discord shortcut fallback (Ctrl+Shift+M / Ctrl+Shift+D).
    """
    act = (action or "mute").lower().strip()
    discord_procs = ["discord.exe", "discordptb.exe", "discordcanary.exe"]
    if not _is_process_running(discord_procs):
        return {"success": False, "error": "Discord is not running."}

    hwnd = find_hwnd_for_app("discord")
    if not hwnd:
        # Try nudging Discord out of tray via discord:// protocol
        try:
            os.startfile("discord:")
            time.sleep(1.2)
            hwnd = find_hwnd_for_app("discord")
        except Exception:
            pass
    if not hwnd:
        return {"success": False, "error": "Discord window handle unavailable."}

    focus_hwnd(hwnd)
    time.sleep(0.35)

    try:
        win_l, win_t, win_r, win_b = win32gui.GetWindowRect(hwnd) if WIN32_AVAILABLE else (0, 0, 1280, 720)
    except Exception:
        win_l, win_t, win_r, win_b = (0, 0, 1280, 720)

    # 1) Deep UIA inspection (higher traversal budget so channels/chat don't starve voice bar)
    controls = []
    if UIA_AVAILABLE:
        snap = snapshot_window_controls(app_hint="discord", max_depth=22, max_items=700, focus=False)
        controls = snap.get("controls", [])

    def _find_discord_btn(keywords: List[str]) -> Optional[Dict[str, Any]]:
        cands = []
        for c in controls:
            text = f"{c['name']} {c['automation_id']}".lower()
            if any(k in text for k in keywords) and c["type"] in ("Button", "ToggleButton", "CheckBox"):
                # Prefer bottom-left Discord user/VC bar
                in_vc_corner = 1 if (c["x"] <= win_l + 480 and c["y"] >= win_b - 220) else 0
                cands.append((in_vc_corner, c["y"], c))
        if not cands:
            return None
        cands.sort(key=lambda item: (-item[0], -item[1]))
        return cands[0][2]

    target_btn = None
    if act in ("mute", "unmute", "toggle", "toggle_mute"):
        btn_unmute = _find_discord_btn(["unmute"])
        btn_mute = _find_discord_btn(["mute"])
        if act == "mute":
            if btn_unmute and "unmute" in btn_unmute["name"].lower():
                return {"success": True, "source": "discord_uia", "message": "Discord microphone is already muted."}
            target_btn = btn_mute
        elif act == "unmute":
            if btn_unmute and "unmute" in btn_unmute["name"].lower():
                target_btn = btn_unmute
            elif btn_mute and btn_mute.get("toggle_state") == 0:
                _set_system_microphone_mute(False)
                return {"success": True, "source": "discord_uia", "message": "Discord microphone is already unmuted."}
            else:
                target_btn = btn_mute
        else:
            target_btn = btn_unmute or btn_mute

        if target_btn and target_btn.get("toggle_state") is not None:
            is_muted = target_btn["toggle_state"] == 1
            if act == "mute" and is_muted:
                return {"success": True, "source": "discord_uia", "message": "Discord microphone is already muted."}
            if act == "unmute" and not is_muted:
                _set_system_microphone_mute(False)
                return {"success": True, "source": "discord_uia", "message": "Discord microphone is already unmuted."}

    elif act in ("deafen", "undeafen"):
        btn_undeaf = _find_discord_btn(["undeafen"])
        btn_deaf = _find_discord_btn(["deafen"])
        target_btn = btn_undeaf if act == "undeafen" and btn_undeaf else btn_deaf

    elif act in ("disconnect", "leave", "leave_vc"):
        target_btn = _find_discord_btn(["disconnect"])

    if target_btn:
        try:
            import pyautogui as gui
            cx = target_btn["x"] + target_btn["width"] // 2
            cy = target_btn["y"] + target_btn["height"] // 2
            gui.click(cx, cy)
            if act == "unmute":
                _set_system_microphone_mute(False)
            return {
                "success": True,
                "source": "discord_uia",
                "message": f"Discord VC action '{act}' completed ({target_btn['name']}).",
            }
        except Exception:
            res = click_uia_control([target_btn["name"] or target_btn["automation_id"]], app_hint="discord", focus=False)
            if res.get("success"):
                if act == "unmute":
                    _set_system_microphone_mute(False)
                return {
                    "success": True,
                    "source": "discord_uia",
                    "message": f"Discord VC action '{act}' completed ({target_btn['name']}).",
                }

    # 2) Electron accessibility disabled? Use cropped bottom-left Gemini Vision click + state check
    try:
        from Tools.screen_vision import locate_target_in_region
        import pyautogui as gui

        crop_w = min(460, max(280, win_r - win_l))
        crop_h = min(220, max(160, win_b - win_t))
        crop_l = win_l
        crop_t = max(win_t, win_b - crop_h)

        if act in ("mute", "unmute", "toggle", "toggle_mute"):
            q = (
                "Find the Discord Microphone Mute/Unmute icon button in the bottom-left user/voice bar. "
                "Set is_active=true ONLY if the microphone icon currently looks muted (red color or has a diagonal slash across it), "
                "and is_active=false if it is currently unmuted (normal white/grey unslashed microphone icon)."
            )
            loc = locate_target_in_region(crop_l, crop_t, crop_w, crop_h, q)
            if loc and loc.get("found"):
                is_muted = loc.get("is_active")
                if act == "mute" and is_muted is True:
                    return {"success": True, "source": "discord_vision", "message": "Discord microphone is already muted."}
                if act == "unmute" and is_muted is False:
                    _set_system_microphone_mute(False)
                    return {"success": True, "source": "discord_vision", "message": "Discord microphone is already unmuted."}
                gui.click(loc["cx"], loc["cy"])
                if act == "unmute":
                    _set_system_microphone_mute(False)
                return {"success": True, "source": "discord_vision", "message": f"Discord microphone {act}d."}

        elif act in ("deafen", "undeafen"):
            q = (
                "Find the Discord Headphones Deafen/Undeafen icon button (next to the microphone icon) in the bottom-left bar. "
                "Set is_active=true if deafened (red/slashed), else false."
            )
            loc = locate_target_in_region(crop_l, crop_t, crop_w, crop_h, q)
            if loc and loc.get("found"):
                gui.click(loc["cx"], loc["cy"])
                return {"success": True, "source": "discord_vision", "message": f"Discord {act} toggled."}

        elif act in ("disconnect", "leave", "leave_vc"):
            q = "Find the Discord Disconnect / Leave Voice Call button (phone with X icon) in the bottom-left voice panel."
            loc = locate_target_in_region(crop_l, crop_t, crop_w, crop_h, q)
            if loc and loc.get("found"):
                gui.click(loc["cx"], loc["cy"])
                return {"success": True, "source": "discord_vision", "message": "Disconnected from Discord voice channel."}
    except Exception as exc:
        print(f"[Discord] Vision fallback error: {exc}")

    # 3) Final fallback while Discord is focused: Discord's built-in shortcut (Ctrl+Shift+M / Ctrl+Shift+D)
    try:
        import pyautogui as gui
        focus_hwnd(hwnd)
        time.sleep(0.15)
        if act in ("mute", "unmute", "toggle", "toggle_mute"):
            gui.hotkey("ctrl", "shift", "m")
            if act == "unmute":
                _set_system_microphone_mute(False)
            return {
                "success": True,
                "source": "discord_hotkey",
                "message": f"Sent Discord mute toggle shortcut (Ctrl+Shift+M).",
            }
        if act in ("deafen", "undeafen"):
            gui.hotkey("ctrl", "shift", "d")
            return {
                "success": True,
                "source": "discord_hotkey",
                "message": f"Sent Discord deafen toggle shortcut (Ctrl+Shift+D).",
            }
    except Exception as exc:
        return {"success": False, "error": str(exc)}

    return {"success": False, "error": "Could not control Discord VC."}


def _find_window_by_title_or_proc(
    title_keywords: Optional[List[str]] = None,
    proc_names: Optional[List[str]] = None,
    prefer_smallest_non_tiny: bool = False,
) -> Optional[int]:
    """Find a visible top-level window matching title keywords and/or process names."""
    if not WIN32_AVAILABLE:
        return None
    tkeys = [k.lower() for k in (title_keywords or [])]
    pnames = {p.lower() for p in (proc_names or [])}
    fg = win32gui.GetForegroundWindow()
    matches: List[Tuple[int, int, int, int]] = []

    def _visit(hwnd: int, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        tl = title.lower()
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            w, h = (r - l), (b - t)
            area = max(0, w) * max(0, h)
        except Exception:
            w, h, area = 0, 0, 0
        if w < 220 or h < 160:
            return True

        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            pname = psutil.Process(pid).name().lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pname = ""

        if "webview" in pname or "updater" in tl:
            return True
        if pnames and pname not in pnames:
            return True
        if tkeys and not any(k in tl for k in tkeys):
            return True

        is_fg = 1 if hwnd == fg else 0
        size_score = -area if prefer_smallest_non_tiny else area
        matches.append((is_fg, size_score, hwnd, area))
        return True

    win32gui.EnumWindows(_visit, None)
    if not matches:
        return None
    matches.sort(key=lambda x: (-x[0], -x[1]))
    return matches[0][2]


def control_google_meet(action: str = "mute") -> Dict[str, Any]:
    """Control microphone or leave call inside an open Google Meet browser tab."""
    act = (action or "mute").lower().strip()
    hwnd = _find_window_by_title_or_proc(
        title_keywords=["meet -", "google meet", "meet.google.com"],
        proc_names=["chrome.exe", "msedge.exe", "brave.exe", "opera.exe", "firefox.exe", "vivaldi.exe"],
    )
    if not hwnd:
        return {"success": False, "error": f"No open Google Meet browser window found, {ADDRESS_AS}."}

    focus_hwnd(hwnd)
    time.sleep(0.35)
    try:
        win_l, win_t, win_r, win_b = win32gui.GetWindowRect(hwnd)
    except Exception:
        win_l, win_t, win_r, win_b = (0, 0, 1920, 1080)

    # 1) Try UIA first (Chrome/Edge Meet exposes "Turn off microphone" / "Turn on microphone")
    if UIA_AVAILABLE:
        snap = snapshot_window_controls(max_depth=20, max_items=600, focus=False)
        controls = snap.get("controls", [])
        if act in ("disconnect", "leave", "leave_vc"):
            for c in controls:
                nl = c["name"].lower()
                if "leave call" in nl or "hang up" in nl:
                    import pyautogui as gui
                    gui.click(c["x"] + c["width"] // 2, c["y"] + c["height"] // 2)
                    return {"success": True, "source": "meet_uia", "message": "Left Google Meet call."}
        else:
            for c in controls:
                nl = c["name"].lower()
                if "microphone" in nl or "turn off mic" in nl or "turn on mic" in nl:
                    is_muted = "turn on" in nl or "unmute" in nl
                    if act == "mute" and is_muted:
                        return {"success": True, "source": "meet_uia", "message": "Google Meet microphone is already muted."}
                    if act == "unmute" and not is_muted:
                        _set_system_microphone_mute(False)
                        return {"success": True, "source": "meet_uia", "message": "Google Meet microphone is already unmuted."}
                    import pyautogui as gui
                    gui.click(c["x"] + c["width"] // 2, c["y"] + c["height"] // 2)
                    if act == "unmute":
                        _set_system_microphone_mute(False)
                    return {"success": True, "source": "meet_uia", "message": f"Google Meet microphone {act}d."}

    # 2) Cropped bottom-center toolbar Vision check + click
    try:
        from Tools.screen_vision import locate_target_in_region
        import pyautogui as gui

        w = max(400, win_r - win_l)
        crop_l = win_l + int(w * 0.15)
        crop_w = int(w * 0.70)
        crop_h = 170
        crop_t = max(win_t, win_b - crop_h)

        if act in ("disconnect", "leave", "leave_vc"):
            q = "Find the red phone Hang up / Leave call button in Google Meet's bottom control bar."
            loc = locate_target_in_region(crop_l, crop_t, crop_w, crop_h, q)
            if loc and loc.get("found"):
                gui.click(loc["cx"], loc["cy"])
                return {"success": True, "source": "meet_vision", "message": "Left Google Meet call."}
        else:
            q = (
                "Find the Microphone mute/unmute button in Google Meet's bottom control bar. "
                "Set is_active=true ONLY if the mic icon is red or has a slash through it (currently muted), "
                "and is_active=false if it is dark/grey without a slash (currently unmuted)."
            )
            loc = locate_target_in_region(crop_l, crop_t, crop_w, crop_h, q)
            if loc and loc.get("found"):
                is_muted = loc.get("is_active")
                if act == "mute" and is_muted is True:
                    return {"success": True, "source": "meet_vision", "message": "Google Meet microphone is already muted."}
                if act == "unmute" and is_muted is False:
                    _set_system_microphone_mute(False)
                    return {"success": True, "source": "meet_vision", "message": "Google Meet microphone is already unmuted."}
                gui.click(loc["cx"], loc["cy"])
                if act == "unmute":
                    _set_system_microphone_mute(False)
                return {"success": True, "source": "meet_vision", "message": f"Google Meet microphone {act}d."}
    except Exception as exc:
        print(f"[GoogleMeet] Vision fallback error: {exc}")

    # 3) Built-in Google Meet shortcut while focused: Ctrl+D
    if act in ("mute", "unmute", "toggle", "toggle_mute"):
        try:
            import pyautogui as gui
            focus_hwnd(hwnd)
            time.sleep(0.15)
            gui.hotkey("ctrl", "d")
            if act == "unmute":
                _set_system_microphone_mute(False)
            return {"success": True, "source": "meet_hotkey", "message": "Sent Google Meet mic toggle (Ctrl+D)."}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    return {"success": False, "error": "Could not control Google Meet."}


def control_whatsapp_call(action: str = "mute") -> Dict[str, Any]:
    """Control microphone or hang up inside WhatsApp Desktop / WhatsApp Web call window."""
    act = (action or "mute").lower().strip()
    # WhatsApp Desktop often opens a separate smaller call window titled "WhatsApp"
    hwnd = _find_window_by_title_or_proc(
        proc_names=["whatsapp.exe", "whatsapp.root.exe"],
        prefer_smallest_non_tiny=True,
    ) or _find_window_by_title_or_proc(
        title_keywords=["whatsapp"],
        proc_names=["chrome.exe", "msedge.exe", "brave.exe", "opera.exe", "firefox.exe"],
    )
    if not hwnd:
        return {"success": False, "error": f"No open WhatsApp window found, {ADDRESS_AS}."}

    focus_hwnd(hwnd)
    time.sleep(0.35)
    try:
        win_l, win_t, win_r, win_b = win32gui.GetWindowRect(hwnd)
    except Exception:
        win_l, win_t, win_r, win_b = (0, 0, 1280, 720)

    # 1) UIA controls in focused WhatsApp call window
    if UIA_AVAILABLE:
        snap = snapshot_window_controls(max_depth=18, max_items=400, focus=False)
        controls = snap.get("controls", [])
        for c in controls:
            nl = f"{c['name']} {c['automation_id']}".lower()
            if act in ("disconnect", "leave", "leave_vc") and any(k in nl for k in ("end call", "hang up", "decline")):
                import pyautogui as gui
                gui.click(c["x"] + c["width"] // 2, c["y"] + c["height"] // 2)
                return {"success": True, "source": "whatsapp_uia", "message": "Ended WhatsApp call."}
            if act in ("mute", "unmute", "toggle", "toggle_mute") and ("mute" in nl or "microphone" in nl):
                is_muted = ("unmute" in nl) or (c.get("toggle_state") == 1)
                if act == "mute" and is_muted:
                    return {"success": True, "source": "whatsapp_uia", "message": "WhatsApp call is already muted."}
                if act == "unmute" and not is_muted:
                    _set_system_microphone_mute(False)
                    return {"success": True, "source": "whatsapp_uia", "message": "WhatsApp call is already unmuted."}
                import pyautogui as gui
                gui.click(c["x"] + c["width"] // 2, c["y"] + c["height"] // 2)
                if act == "unmute":
                    _set_system_microphone_mute(False)
                return {"success": True, "source": "whatsapp_uia", "message": f"WhatsApp microphone {act}d."}

    # 2) Cropped WhatsApp call bottom bar Vision check + click
    try:
        from Tools.screen_vision import locate_target_in_region
        import pyautogui as gui

        w = max(260, win_r - win_l)
        crop_h = min(220, max(140, (win_b - win_t) // 2))
        crop_t = max(win_t, win_b - crop_h)
        if act in ("disconnect", "leave", "leave_vc"):
            q = "Find the red End call / Hang up phone button at the bottom of the WhatsApp call window."
            loc = locate_target_in_region(win_l, crop_t, w, crop_h, q)
            if loc and loc.get("found"):
                gui.click(loc["cx"], loc["cy"])
                return {"success": True, "source": "whatsapp_vision", "message": "Ended WhatsApp call."}
        else:
            q = (
                "Find the Microphone mute/unmute button in the WhatsApp call controls bar. "
                "Set is_active=true ONLY if the mic icon is highlighted/white/slashed indicating it is currently muted, "
                "else is_active=false."
            )
            loc = locate_target_in_region(win_l, crop_t, w, crop_h, q)
            if loc and loc.get("found"):
                is_muted = loc.get("is_active")
                if act == "mute" and is_muted is True:
                    return {"success": True, "source": "whatsapp_vision", "message": "WhatsApp microphone is already muted."}
                if act == "unmute" and is_muted is False:
                    _set_system_microphone_mute(False)
                    return {"success": True, "source": "whatsapp_vision", "message": "WhatsApp microphone is already unmuted."}
                gui.click(loc["cx"], loc["cy"])
                if act == "unmute":
                    _set_system_microphone_mute(False)
                return {"success": True, "source": "whatsapp_vision", "message": f"WhatsApp microphone {act}d."}
    except Exception as exc:
        print(f"[WhatsApp] Vision fallback error: {exc}")

    return {"success": False, "error": f"Could not find active WhatsApp call mic button, {ADDRESS_AS}."}


def control_generic_call_app(action: str, app_name: str, proc_names: List[str], shortcut: Tuple[str, ...]) -> Dict[str, Any]:
    """Focus Zoom / Teams window and toggle mute via UIA or app shortcut."""
    act = (action or "mute").lower().strip()
    hwnd = _find_window_by_title_or_proc(proc_names=proc_names, title_keywords=[app_name.lower()])
    if not hwnd:
        return {"success": False, "error": f"{app_name} window is not open."}

    focus_hwnd(hwnd)
    time.sleep(0.3)
    if UIA_AVAILABLE:
        res = click_uia_control(["unmute" if act == "unmute" else "mute", "microphone"], app_hint=app_name.lower(), focus=False)
        if res.get("success"):
            if act == "unmute":
                _set_system_microphone_mute(False)
            return {"success": True, "source": f"{app_name.lower()}_uia", "message": f"{app_name} microphone {act}d."}

    try:
        import pyautogui as gui
        gui.hotkey(*shortcut)
        if act == "unmute":
            _set_system_microphone_mute(False)
        return {"success": True, "source": f"{app_name.lower()}_hotkey", "message": f"Sent {app_name} mic toggle shortcut."}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def control_microphone(action: str = "mute", target_app: str = "auto") -> Dict[str, Any]:
    """
    App-scoped microphone / call controller:
    - discord -> controls Discord window (UIA -> Vision -> Ctrl+Shift+M)
    - google_meet / meet -> controls Google Meet browser tab (UIA -> Vision -> Ctrl+D)
    - whatsapp -> controls WhatsApp call window (UIA -> Vision)
    - zoom / teams -> controls Zoom / Teams window
    - system -> explicitly mutes/unmutes Windows hardware microphone via pycaw
    - auto -> picks the active/open call app cleanly, NEVER hardware-muting Windows mic
      during a 'mute' request so BUDDHA's SpeechToText listener never gets deafened.
    """
    act = (action or "mute").lower().strip()
    target = (target_app or "auto").lower().strip().replace(" ", "_")

    if target in ("discord", "vc"):
        res = control_discord_vc(act)
        return res if res.get("success") else {"success": False, "message": res.get("error", f"Could not {act} Discord.")}

    if target in ("google_meet", "meet"):
        res = control_google_meet(act)
        return res if res.get("success") else {"success": False, "message": res.get("error", f"Could not {act} Google Meet.")}

    if target in ("whatsapp", "wa"):
        res = control_whatsapp_call(act)
        return res if res.get("success") else {"success": False, "message": res.get("error", f"Could not {act} WhatsApp.")}

    if target == "zoom":
        res = control_generic_call_app(act, "Zoom", ["zoom.exe"], ("alt", "a"))
        return res if res.get("success") else {"success": False, "message": res.get("error", "Zoom not found.")}

    if target in ("teams", "ms_teams"):
        res = control_generic_call_app(act, "Teams", ["ms-teams.exe", "teams.exe"], ("ctrl", "shift", "m"))
        return res if res.get("success") else {"success": False, "message": res.get("error", "Teams not found.")}

    if target == "system":
        if act == "mute":
            res = _set_system_microphone_mute(True)
            if res.get("success"):
                res["message"] = "Windows system microphone muted. Note: voice commands won't reach me until you unmute."
            return res
        if act == "unmute":
            return _set_system_microphone_mute(False)
        return _set_system_microphone_mute(None)

    # 'auto': check active/open voice apps (Google Meet -> WhatsApp Call -> Discord -> Zoom -> Teams)
    if _find_window_by_title_or_proc(title_keywords=["meet -", "google meet", "meet.google.com"], proc_names=["chrome.exe", "msedge.exe", "brave.exe", "opera.exe", "firefox.exe"]):
        res = control_google_meet(act)
        if res.get("success"):
            return res

    if _is_process_running(["discord.exe", "discordptb.exe", "discordcanary.exe"]):
        res = control_discord_vc(act)
        if res.get("success"):
            return res

    if _is_process_running(["whatsapp.exe", "whatsapp.root.exe"]):
        res = control_whatsapp_call(act)
        if res.get("success"):
            return res

    if act == "unmute":
        return _set_system_microphone_mute(False)

    return {
        "success": False,
        "message": f"Tell me which app to {act} — like Discord, Google Meet, or WhatsApp, {ADDRESS_AS}.",
    }

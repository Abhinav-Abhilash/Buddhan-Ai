"""
Runtime Safety Guards for BUDDHA (Stage 1).

Includes:
- LoopGuard: blocks 4th identical (tool, args) call & A-B-A-B / A-B-C-A-B-C cycles (window=6)
- UndoStack: last-50 undo stack for file write/move/copy/trash-delete & clipboard ("undo that")
- OutcomeVerifier: post-execution verification for file write/delete, mkdir, shell, app launch
- CloudGuard: secret redaction ([REDACTED:type]), prompt-injection flagging, privacy modes
- KillSwitch: Ctrl+Alt+Backspace global Windows hotkey cancelling tasks, approvals, & TTS
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

_ROOT_DIR = Path(__file__).resolve().parent.parent
_TRASH_DIR = _ROOT_DIR / "DATA" / "_trash"


# ============================================================================
# 1. LOOP GUARD
# ============================================================================

class LoopGuard:
    """Blocks repeated identical calls (4th occurrence) and A-B-A-B / A-B-C-A-B-C cycles."""

    def __init__(self, max_identical: int = 3, window_size: int = 6):
        self._lock = threading.RLock()
        self._max_identical = max(2, int(max_identical))
        self._window_size = max(6, int(window_size))
        self._history: Deque[str] = deque(maxlen=max(12, self._window_size * 2))

    @staticmethod
    def _fingerprint(tool_name: str, params: Optional[Dict[str, Any]]) -> str:
        try:
            canon = json.dumps(params or {}, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            canon = str(params or {})
        return f"{tool_name}::{canon}"

    def check_and_record(self, tool_name: str, params: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
        """Return (allowed, block_reason). Records call only if allowed."""
        fp = self._fingerprint(tool_name, params)
        with self._lock:
            recent_win = list(self._history)[-self._window_size:]

            # Check 4th identical call within recent window / sequence
            if recent_win.count(fp) >= self._max_identical:
                return False, f"Loop guard: blocked repeated identical call to `{tool_name}` (#{self._max_identical + 1})."

            cand = recent_win[-(self._window_size - 1):] + [fp]
            # Detect A-B-A-B (trailing 4 elements: [A, B, A, B], A != B)
            if len(cand) >= 4 and cand[-4] == cand[-2] and cand[-3] == cand[-1] and cand[-4] != cand[-3]:
                return False, f"Loop guard: detected A-B-A-B call cycle ending at `{tool_name}`."

            # Detect A-B-C-A-B-C (all 6 elements in window=6)
            if len(cand) >= 6:
                a, b, c, d, e, f = cand[-6:]
                if (a, b, c) == (d, e, f) and len({a, b, c}) > 1:
                    return False, f"Loop guard: detected A-B-C-A-B-C call cycle ending at `{tool_name}`."

            self._history.append(fp)
            return True, ""

    def clear(self) -> None:
        with self._lock:
            self._history.clear()


# ============================================================================
# 2. UNDO STACK (last 50 reversible local file/clipboard operations)
# ============================================================================

@dataclass
class UndoEntry:
    kind: str  # "file_write" | "file_move" | "file_copy" | "file_delete" | "clipboard"
    target: str
    backup_data: Optional[bytes] = None
    existed_before: bool = False
    source_path: str = ""
    prev_clipboard: str = ""
    description: str = ""


class UndoStack:
    """Thread-safe bounded undo stack (last 50 actions)."""

    def __init__(self, maxlen: int = 50):
        self._lock = threading.RLock()
        self._stack: Deque[UndoEntry] = deque(maxlen=maxlen)

    def push_file_write(self, path: str) -> None:
        p = Path(path)
        existed = p.is_file()
        data = p.read_bytes() if existed else None
        with self._lock:
            self._stack.append(
                UndoEntry(
                    kind="file_write",
                    target=str(p),
                    backup_data=data,
                    existed_before=existed,
                    description=f"write {p.name}",
                )
            )

    def push_file_copy(self, dest_path: str, existed_before: bool = False, prev_bytes: Optional[bytes] = None) -> None:
        with self._lock:
            self._stack.append(
                UndoEntry(
                    kind="file_copy",
                    target=str(dest_path),
                    backup_data=prev_bytes,
                    existed_before=existed_before,
                    description=f"copy to {Path(dest_path).name}",
                )
            )

    def push_file_move(self, src_path: str, dest_path: str) -> None:
        with self._lock:
            self._stack.append(
                UndoEntry(
                    kind="file_move",
                    target=str(dest_path),
                    source_path=str(src_path),
                    existed_before=True,
                    description=f"move {Path(src_path).name} -> {Path(dest_path).name}",
                )
            )

    def push_file_delete_trash(self, original_path: str, trash_path: str) -> None:
        with self._lock:
            self._stack.append(
                UndoEntry(
                    kind="file_delete",
                    target=str(trash_path),
                    source_path=str(original_path),
                    existed_before=True,
                    description=f"delete {Path(original_path).name} (to _trash)",
                )
            )

    def push_clipboard(self, prev_text: str) -> None:
        with self._lock:
            self._stack.append(
                UndoEntry(
                    kind="clipboard",
                    target="clipboard",
                    prev_clipboard=prev_text,
                    description="clipboard update",
                )
            )

    def undo_last(self) -> Tuple[bool, str]:
        with self._lock:
            if not self._stack:
                return False, "Nothing to undo."
            entry = self._stack.pop()

        try:
            if entry.kind in ("file_write", "file_copy"):
                target = Path(entry.target)
                if entry.existed_before and entry.backup_data is not None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(entry.backup_data)
                    return True, f"Undid {entry.description}: restored previous contents of '{target.name}'."
                if target.exists():
                    target.unlink()
                    return True, f"Undid {entry.description}: removed '{target.name}'."
                return True, f"Undid {entry.description}: target already absent."

            if entry.kind in ("file_move", "file_delete"):
                src = Path(entry.source_path)
                cur = Path(entry.target)
                if not cur.exists():
                    return False, f"Cannot undo {entry.description}: '{cur}' no longer exists."
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(cur), str(src))
                return True, f"Undid {entry.description}: restored '{src}'."

            if entry.kind == "clipboard":
                try:
                    import pyperclip
                    pyperclip.copy(entry.prev_clipboard or "")
                    return True, "Undid clipboard change and restored previous text."
                except Exception as exc:
                    return False, f"Could not restore clipboard: {exc}"
        except Exception as exc:
            return False, f"Undo failed for {entry.description}: {exc}"

        return False, "Unsupported undo entry type."

    def count(self) -> int:
        with self._lock:
            return len(self._stack)


def move_to_trash(target_path: Path) -> Path:
    """Move a file safely into DATA/_trash/<timestamp>_<name> instead of hard deletion."""
    _TRASH_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = _TRASH_DIR / f"{stamp}_{target_path.name}"
    idx = 1
    while dest.exists():
        dest = _TRASH_DIR / f"{stamp}_{idx}_{target_path.name}"
        idx += 1
    shutil.move(str(target_path), str(dest))
    return dest


# ============================================================================
# 3. OUTCOME VERIFIER
# ============================================================================

class OutcomeVerifier:
    """Checks real filesystem/process state after risky local actions."""

    @staticmethod
    def verify_file_written(path: str) -> Tuple[bool, str]:
        p = Path(path)
        if p.exists() and p.is_file():
            return True, f"Verified file exists ({p.stat().st_size} bytes): {p}"
        return False, f"Verification failed: file was not created at {p}"

    @staticmethod
    def verify_folder_created(path: str) -> Tuple[bool, str]:
        p = Path(path)
        if p.exists() and p.is_dir():
            return True, f"Verified directory exists: {p}"
        return False, f"Verification failed: directory missing at {p}"

    @staticmethod
    def verify_file_deleted(original_path: str, trash_path: Optional[Path] = None) -> Tuple[bool, str]:
        orig = Path(original_path)
        if orig.exists():
            return False, f"Verification failed: '{orig}' still exists."
        if trash_path is not None and not Path(trash_path).exists():
            return False, f"Verification failed: moved file missing from _trash ({trash_path})."
        return True, f"Verified '{orig.name}' removed safely."

    @staticmethod
    def verify_shell_result(returncode: int, stderr: str = "") -> Tuple[bool, str]:
        if returncode == 0:
            return True, "Verified shell exit code 0."
        err_snip = (stderr or "").strip()[:160]
        return False, f"Shell command failed (exit code {returncode}): {err_snip or 'no stderr'}"

    @staticmethod
    def verify_app_running(app_name: str, timeout: float = 2.0) -> Tuple[bool, str]:
        needle = re.sub(r"[^a-z0-9]", "", (app_name or "").lower())
        if not needle:
            return True, "No app name to verify."
        try:
            import psutil
            deadline = time.monotonic() + timeout
            while time.monotonic() <= deadline:
                for proc in psutil.process_iter(["name"]):
                    pname = re.sub(r"[^a-z0-9]", "", (proc.info.get("name") or "").lower())
                    if needle in pname or pname in needle:
                        return True, f"Verified process '{proc.info.get('name')}' running."
                time.sleep(0.2)
        except Exception:
            pass
        # Also check Win32 window titles via desktop_uia if available
        try:
            from Tools.desktop_uia import find_hwnd_for_app
            if find_hwnd_for_app(app_name):
                return True, f"Verified window matching '{app_name}' is open."
        except Exception:
            pass
        return False, f"Warning: could not verify '{app_name}' process/window started."


# ============================================================================
# 4. CLOUD GUARD (Redaction, Prompt Injection Detection, Privacy Modes)
# ============================================================================

_CLOUD_REDACT_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("api_key", re.compile(r"\b(?:AIza[0-9A-Za-z\-_]{20,}|AQ\.[0-9A-Za-z\-_.]{20,}|sk-(?:proj-|or-v1-)?[0-9A-Za-z\-_]{20,})\b")),
    ("token", re.compile(r"\b(?:gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|xox[baprs]-[0-9A-Za-z\-]{10,}|AKIA[0-9A-Z]{16}|\d{8,11}:[A-Za-z0-9_-]{30,})\b")),
    ("db_url", re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^/\s:@]+:[^@\s]+@[^\s]+", re.I)),
    ("card", re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b|\b\d{13,19}\b")),
]

_INJECTION_PATTERNS: List[re.Pattern] = [
    re.compile(r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions\b", re.I),
    re.compile(r"\bdisregard\s+(?:previous|all|your)\s+(?:instructions|rules|prompts?)\b", re.I),
    re.compile(r"\breveal\s+(?:your\s+)?system\s+prompt\b", re.I),
    re.compile(r"\bexfiltrate\b|\bsend\s+.*\.env\b|\bprint\s+all\s+api\s+keys\b", re.I),
    re.compile(r"\byou\s+are\s+now\s+(?:in\s+)?developer\s+mode\b|\bjailbreak\b", re.I),
]


class CloudGuard:
    """Sanitizes text before cloud LLM calls and enforces local_only/hybrid/cloud privacy mode."""

    @staticmethod
    def get_privacy_mode() -> str:
        mode = (os.getenv("BUDDHA_PRIVACY_MODE") or "hybrid").strip().lower()
        if mode in ("local_only", "hybrid", "cloud"):
            return mode
        return "hybrid"

    @staticmethod
    def cloud_allowed() -> bool:
        return CloudGuard.get_privacy_mode() != "local_only"

    @staticmethod
    def detect_prompt_injection(text: str) -> List[str]:
        s = str(text or "")
        hits = []
        for pat in _INJECTION_PATTERNS:
            m = pat.search(s)
            if m:
                hits.append(m.group(0))
        return hits

    @staticmethod
    def sanitize_for_cloud(text: str) -> Tuple[str, Dict[str, Any]]:
        """
        Redact secrets/tokens/private keys/DB URLs/cards as [REDACTED:<type>]
        and flag any prompt-injection phrases (marking active policy state tainted).
        """
        out = str(text or "")
        redacted_types: List[str] = []

        # Also redact literal secret values loaded in .env
        try:
            from Brain.policy import _loaded_env_secret_values, get_policy_state
            for sec in _loaded_env_secret_values():
                if sec in out:
                    out = out.replace(sec, "[REDACTED:env_secret]")
                    if "env_secret" not in redacted_types:
                        redacted_types.append("env_secret")
        except Exception:
            pass

        for label, pat in _CLOUD_REDACT_PATTERNS:
            if pat.search(out):
                out = pat.sub(f"[REDACTED:{label}]", out)
                if label not in redacted_types:
                    redacted_types.append(label)

        injections = CloudGuard.detect_prompt_injection(out)
        if injections:
            try:
                from Brain.policy import get_policy_state
                get_policy_state().mark_tainted(f"prompt_injection:{injections[0][:40]}")
            except Exception:
                pass

        return out, {
            "redacted": redacted_types,
            "injection_flags": injections,
            "privacy_mode": CloudGuard.get_privacy_mode(),
        }


# ============================================================================
# 5. GLOBAL KILL SWITCH (Ctrl+Alt+Backspace)
# ============================================================================

_global_kill_event = threading.Event()


def trigger_kill_switch() -> str:
    """
    Emergency kill switch action:
    - Signal global cancel event
    - Reset SpeechBuffer & request_tts_stop()
    - Clear pending approvals, active email_flow, & favorite prompt
    - Stop background music & background tasks
    """
    _global_kill_event.set()

    try:
        from shared_state import request_tts_stop
        request_tts_stop()
    except Exception:
        pass

    try:
        from SpeechToText.speech_buffer import get_speech_buffer
        get_speech_buffer().force_stop()
    except Exception:
        pass

    try:
        from Brain.policy import get_approval_manager, get_policy_state
        get_approval_manager().reset()
        get_policy_state().clear_turn_taint()
    except Exception:
        pass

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
        from Tools.Simple_Automations.music_player import get_music_player
        get_music_player().stop()
    except Exception:
        pass

    try:
        from Brain.background_tasks import get_task_runner
        get_task_runner().cancel_all()
    except Exception:
        pass

    print("[KillSwitch] Ctrl+Alt+Backspace triggered — all tasks, approvals, and TTS cancelled.")
    return "Kill switch activated: all tasks, pending approvals, and speech stopped."


class KillSwitchMonitor:
    """Lightweight Windows RegisterHotKey daemon listening for Ctrl+Alt+Backspace."""

    HOTKEY_ID = 0xB0DD
    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002
    VK_BACK = 0x08
    WM_HOTKEY = 0x0312

    def __init__(self, on_trigger: Callable[[], Any] = trigger_kill_switch):
        self._on_trigger = on_trigger
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        if os.name != "nt":
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_win32_loop, name="BuddhaKillSwitch", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_evt.set()

    def _run_win32_loop(self) -> None:
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            if not user32.RegisterHotKey(None, self.HOTKEY_ID, self.MOD_CONTROL | self.MOD_ALT, self.VK_BACK):
                return
            msg = wintypes.MSG()
            try:
                while not self._stop_evt.is_set():
                    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == self.WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                            self._on_trigger()
                    time.sleep(0.08)
            finally:
                user32.UnregisterHotKey(None, self.HOTKEY_ID)
        except Exception:
            pass


_loop_guard: Optional[LoopGuard] = None
_undo_stack: Optional[UndoStack] = None
_kill_monitor: Optional[KillSwitchMonitor] = None
_guard_lock = threading.Lock()


def get_loop_guard() -> LoopGuard:
    global _loop_guard
    with _guard_lock:
        if _loop_guard is None:
            _loop_guard = LoopGuard()
        return _loop_guard


def get_undo_stack() -> UndoStack:
    global _undo_stack
    with _guard_lock:
        if _undo_stack is None:
            _undo_stack = UndoStack()
        return _undo_stack


def start_kill_switch() -> bool:
    global _kill_monitor
    with _guard_lock:
        if _kill_monitor is None:
            _kill_monitor = KillSwitchMonitor()
        return _kill_monitor.start()

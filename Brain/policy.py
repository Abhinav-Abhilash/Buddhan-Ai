"""
Deterministic Security Policy & Risk-Tier Engine for BUDDHA (Stage 1).

Risk Tiers (decided purely in code, never by the LLM):
- T0: Observe / read-only (always runs)
- T1: Reversible local / media / draft actions (runs unless task is tainted)
- T2: Consequential write / send / post / default shell (requires user "yes";
      session-wide grant allowed EXCEPT for shell_run)
- T3: Destructive delete / registry / scheduled task / runas / power / file_delete
      (requires exact phrase "yes, <action> it")

Also handles:
- Shell command classifier
- file_delete strict path allowlist (BUDDHA_ALLOWED_DIRS) & protected system paths
- Taint propagation after reading untrusted external data
- Egress secret/PII leakage checks before web/HTTP tools
- Stateful non-blocking approval manager for voice/typed confirmations
"""

from __future__ import annotations

import os
import re
import threading
import time
from difflib import SequenceMatcher
from enum import IntEnum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_ROOT_DIR = Path(__file__).resolve().parent.parent

class RiskTier(IntEnum):
    T0 = 0  # Observe / read-only
    T1 = 1  # Reversible
    T2 = 2  # Consequential (send/post/write/shell)
    T3 = 3  # Destructive (delete/registry/system/runas/t3-shell)

    @property
    def label(self) -> str:
        return f"T{int(self)}"


# Deterministic base tiers for every registered tool
TOOL_TIERS: Dict[str, RiskTier] = {
    # T0: Read / observe
    "get_weather": RiskTier.T0,
    "answer_query": RiskTier.T0,
    "gmail_check_unread": RiskTier.T0,
    "gmail_summarize": RiskTier.T0,
    "gmail_search": RiskTier.T0,
    "calendar_today": RiskTier.T0,
    "drive_list": RiskTier.T0,
    "drive_read_doc": RiskTier.T0,
    "mcp_web_search": RiskTier.T0,
    "mcp_github_search": RiskTier.T0,
    "mcp_image_search": RiskTier.T0,
    "mcp_fetch_url": RiskTier.T0,
    "browser_snapshot": RiskTier.T0,
    "browser_screenshot": RiskTier.T0,
    "analyze_screen": RiskTier.T0,
    "guide_ui": RiskTier.T0,
    "gods_eye": RiskTier.T0,
    "show_avatar": RiskTier.T0,
    "query_action_log": RiskTier.T0,
    "dry_run": RiskTier.T0,
    "list_skills": RiskTier.T0,
    "memory_recall_chat": RiskTier.T0,
    "clipboard_search": RiskTier.T0,
    "task_status": RiskTier.T0,
    "morning_briefing": RiskTier.T0,
    "outbox_manage": RiskTier.T0,
    "cancel_task": RiskTier.T1,
    "deep_research": RiskTier.T1,

    # T1: Reversible local UI / media / drafts
    "play_music_spotify": RiskTier.T1,
    "play_music_youtube": RiskTier.T1,
    "music_control": RiskTier.T1,
    "open_app": RiskTier.T1,
    "open_web": RiskTier.T1,
    "close_window": RiskTier.T1,
    "volume_control": RiskTier.T1,
    "mic_control": RiskTier.T1,
    "click_ui": RiskTier.T1,
    "stop_chat": RiskTier.T1,
    "research_chatgpt": RiskTier.T1,
    "find_claude": RiskTier.T1,
    "find_gemini": RiskTier.T1,
    "browser_navigate": RiskTier.T1,
    "browser_navigate_back": RiskTier.T1,
    "browser_navigate_forward": RiskTier.T1,
    "browser_tabs": RiskTier.T1,
    "browser_resize": RiskTier.T1,
    "browser_wait_for": RiskTier.T1,
    "browser_hover": RiskTier.T1,
    "draft_email_flow": RiskTier.T1,
    "undo_action": RiskTier.T1,
    "set_persona": RiskTier.T1,
    "reload_skills": RiskTier.T1,
    "enroll_voice": RiskTier.T1,
    "scheduler_manage": RiskTier.T1,
    "run_routine": RiskTier.T1,

    # T2: Consequential (writes, external sends/posts, browser typing, phone, shell default)
    "create_file": RiskTier.T2,
    "file_write": RiskTier.T2,
    "file_move": RiskTier.T2,
    "file_copy": RiskTier.T2,
    "create_obsidian_note": RiskTier.T2,
    "calendar_create_event": RiskTier.T2,
    "drive_create_doc": RiskTier.T2,
    "sheets_log": RiskTier.T2,
    "send_whatsapp": RiskTier.T2,
    "whatsapp_chat": RiskTier.T2,
    "gmail_send": RiskTier.T2,
    "gmail_send_draft": RiskTier.T2,
    "browser_click": RiskTier.T2,
    "browser_type": RiskTier.T2,
    "browser_press_key": RiskTier.T2,
    "browser_fill_form": RiskTier.T2,
    "browser_select_option": RiskTier.T2,
    "browser_handle_dialog": RiskTier.T2,
    "browser_close": RiskTier.T1,
    "phone_control": RiskTier.T2,
    "close_app": RiskTier.T2,
    "shell_run": RiskTier.T2,

    # T3: Destructive / arbitrary code / system
    "file_delete": RiskTier.T3,
    "drive_delete_file": RiskTier.T3,
    "gmail_delete_draft": RiskTier.T3,
    "browser_evaluate": RiskTier.T3,
    "system_shutdown": RiskTier.T3,
    "system_restart": RiskTier.T3,
}

# Tools that read untrusted external content and taint the active task
TAINT_SOURCES = {
    "gmail_check_unread",
    "gmail_summarize",
    "gmail_search",
    "drive_read_doc",
    "mcp_fetch_url",
    "mcp_web_search",
    "mcp_github_search",
    "browser_snapshot",
    "browser_evaluate",
    "clipboard_search",
    "file_read",
}

# Web / external HTTP egress tools checked for secret/PII exfiltration
WEB_EGRESS_TOOLS = {
    "mcp_web_search",
    "mcp_github_search",
    "mcp_image_search",
    "mcp_fetch_url",
    "open_web",
    "browser_navigate",
    "browser_type",
    "browser_fill_form",
    "research_chatgpt",
    "find_claude",
    "find_gemini",
}

# Patterns that escalate shell_run from T2 -> T3
_SHELL_T3_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("delete", re.compile(r"(?:^|[;&|\s])(?:del|erase|rd|rmdir|rm|remove-item|ri)\b", re.I)),
    ("registry", re.compile(r"(?:^|[;&|\s])(?:reg(?:\.exe)?\s+(?:add|delete|import|restore|copy|load)|regedit|set-itemproperty.*hk(?:lm|cu|cr|u):|new-itemproperty.*hk)", re.I)),
    ("scheduled_task", re.compile(r"(?:^|[;&|\s])(?:schtasks(?:\.exe)?|register-scheduledtask|new-scheduledtask)\b", re.I)),
    ("runas", re.compile(r"(?:^|[;&|\s])(?:runas(?:\.exe)?|start-process\b[^;&|]*-verb\s+runas)\b", re.I)),
    ("system_power_or_disk", re.compile(r"(?:^|[;&|\s])(?:format(?:\.com)?|diskpart|bcdedit|shutdown|restart-computer|stop-computer|cipher\s+/w)\b", re.I)),
    ("security_or_perms", re.compile(r"(?:^|[;&|\s])(?:takeown|icacls|cacls|net\s+(?:user|localgroup)|set-mppreference|vssadmin\s+delete)\b", re.I)),
]

# Never allow session-wide grant for shell_run
NO_SESSION_GRANT_TOOLS = {"shell_run"}

_ACTION_WORD_MAP = {
    "file_delete": "delete",
    "drive_delete_file": "delete",
    "gmail_delete_draft": "delete",
    "shell_run": "run",
    "browser_evaluate": "execute",
    "system_shutdown": "shutdown",
    "system_restart": "restart",
}


def classify_shell_command(command: str) -> Tuple[RiskTier, str]:
    """Classify shell command deterministically: T2 default, T3 if destructive/registry/schtasks/runas."""
    cmd = (command or "").strip()
    if not cmd:
        return RiskTier.T2, "empty"
    reasons = [name for name, pat in _SHELL_T3_PATTERNS if pat.search(cmd)]
    if reasons:
        return RiskTier.T3, ",".join(reasons)
    return RiskTier.T2, "shell_default"


def get_tool_tier(tool_name: str, params: Optional[Dict[str, Any]] = None) -> Tuple[RiskTier, str]:
    """Return deterministic (RiskTier, reason) for tool_name + params."""
    params = params or {}
    if tool_name == "shell_run":
        tier, reason = classify_shell_command(str(params.get("command", "")))
        return tier, reason

    if tool_name == "scheduler_manage" and str(params.get("action", "")).lower() == "list":
        return RiskTier.T0, "scheduler_list"

    if tool_name == "email_send" or tool_name in ("gmail_send", "gmail_send_draft"):
        return RiskTier.T2, "external_email_send"

    tier = TOOL_TIERS.get(tool_name)
    if tier is None:
        # Unknown/dynamic tools (such as external MCP tools) default safely to T2
        return RiskTier.T2, "default_t2"
    return tier, "policy_table"


def required_approval_verb(tool_name: str) -> str:
    return _ACTION_WORD_MAP.get(tool_name, "do")


def get_allowed_dirs() -> List[Path]:
    """Parse BUDDHA_ALLOWED_DIRS from environment (.env)."""
    raw = os.getenv("BUDDHA_ALLOWED_DIRS", "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in re.split(r"[;,]", raw) if p.strip()]
    out: List[Path] = []
    for p in parts:
        try:
            out.append(Path(p).expanduser().resolve())
        except Exception:
            continue
    return out


def _is_subpath(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_delete_path(target_path: str, allowed_dirs: Optional[List[Path]] = None) -> Tuple[bool, str, Optional[Path]]:
    """
    Strictly validate `file_delete` path.
    Refuses system paths (C:\\Windows, Program Files, user profile root, drive roots,
    repo .git and .env) and requires target to live inside BUDDHA_ALLOWED_DIRS.
    """
    raw = (target_path or "").strip()
    if not raw:
        return False, "No file path provided.", None

    try:
        resolved = Path(raw).expanduser().resolve()
    except Exception as exc:
        return False, f"Invalid path '{raw}': {exc}", None

    # Drive root (e.g. C:\, E:\)
    if resolved.parent == resolved:
        return False, f"Refused: cannot delete drive root '{resolved}'.", None

    # User profile root itself
    home = Path.home().resolve()
    if resolved == home:
        return False, f"Refused: cannot delete user profile root '{resolved}'.", None

    # Protected OS/system paths
    protected_roots: List[Path] = [
        Path(os.environ.get("WINDIR", r"C:\Windows")).resolve(),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")).resolve(),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")).resolve(),
        Path(os.environ.get("ProgramData", r"C:\ProgramData")).resolve(),
    ]
    for p_root in protected_roots:
        if resolved == p_root or _is_subpath(resolved, p_root):
            return False, f"Refused protected system path: '{resolved}'.", None

    # Repo .git and .env protection
    git_dir = (_ROOT_DIR / ".git").resolve()
    env_file = (_ROOT_DIR / ".env").resolve()
    if resolved == git_dir or _is_subpath(resolved, git_dir):
        return False, "Refused: cannot delete repository .git directory.", None
    if resolved == env_file or (resolved.parent == _ROOT_DIR.resolve() and resolved.name.startswith(".env")):
        return False, f"Refused: cannot delete environment file '{resolved.name}'.", None

    dirs = allowed_dirs if allowed_dirs is not None else get_allowed_dirs()
    if not dirs:
        return False, "Refused: BUDDHA_ALLOWED_DIRS is not configured in .env.", None

    inside = any(resolved != d and _is_subpath(resolved, d) for d in dirs)
    if not inside:
        return False, f"Refused: '{resolved}' is outside BUDDHA_ALLOWED_DIRS.", None

    return True, "ok", resolved


def _loaded_env_secret_values() -> List[str]:
    """Return configured sensitive values from env (for leak blocking without logging them)."""
    keys = (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "APPS_SCRIPT_URL",
        "APPS_SCRIPT_TOKEN",
        "WHATSAPP_TOKEN",
        "PG_PASSWORD",
    )
    vals: List[str] = []
    for k in keys:
        v = (os.getenv(k) or "").strip()
        if v and len(v) >= 8 and "YOUR_" not in v:
            vals.append(v)
    return vals


_EGRESS_SECRET_PATTERNS = (
    ("api_key", re.compile(r"\b(?:AIza[0-9A-Za-z\-_]{20,}|AQ\.[0-9A-Za-z\-_.]{20,}|sk-(?:proj-|or-v1-)?[0-9A-Za-z\-_]{20,})\b")),
    ("token", re.compile(r"\b(?:gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|\d{8,11}:[A-Za-z0-9_-]{30,})\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("db_url", re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^/\s:@]+:[^@\s]+@", re.I)),
    ("card_number", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
)


def check_egress_allowed(tool_name: str, params: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    """Block secrets/PII from leaking out to web search or external HTTP tools."""
    if tool_name not in WEB_EGRESS_TOOLS or not params:
        return True, ""

    blob_parts = []
    for k, v in params.items():
        if isinstance(v, (str, list, dict)):
            blob_parts.append(str(v))
    blob = " ".join(blob_parts)

    for sec in _loaded_env_secret_values():
        if sec in blob:
            return False, f"Blocked by egress policy: attempted to send configured secret to {tool_name}."

    for label, pat in _EGRESS_SECRET_PATTERNS:
        if pat.search(blob):
            return False, f"Blocked by egress policy: detected {label} in {tool_name} arguments."

    return True, ""


class PolicyState:
    """Thread-safe taint state and session-level T2 approval grants."""

    def __init__(self):
        self._lock = threading.RLock()
        self._tainted: bool = False
        self._taint_sources: List[str] = []
        self._session_grants: set[str] = set()

    def clear_turn_taint(self) -> None:
        with self._lock:
            self._tainted = False
            self._taint_sources.clear()

    def mark_tainted(self, source: str) -> None:
        with self._lock:
            self._tainted = True
            if source and source not in self._taint_sources:
                self._taint_sources.append(source)

    def is_tainted(self) -> bool:
        with self._lock:
            return self._tainted

    def taint_summary(self) -> str:
        with self._lock:
            return ", ".join(self._taint_sources[-3:]) if self._taint_sources else ""

    def grant_session(self, tool_name: str) -> bool:
        if tool_name in NO_SESSION_GRANT_TOOLS:
            return False
        with self._lock:
            self._session_grants.add(tool_name)
            return True

    def has_session_grant(self, tool_name: str) -> bool:
        if tool_name in NO_SESSION_GRANT_TOOLS:
            return False
        with self._lock:
            return tool_name in self._session_grants

    def clear_all(self) -> None:
        with self._lock:
            self._tainted = False
            self._taint_sources.clear()
            self._session_grants.clear()

    def needs_approval(self, tool_name: str, tier: RiskTier) -> Tuple[bool, str]:
        """Return (needs_approval, reason)."""
        with self._lock:
            if tier == RiskTier.T0:
                return False, "t0_observe"
            if tier == RiskTier.T1:
                if self._tainted:
                    return True, f"tainted({self.taint_summary()})"
                return False, "t1_reversible"
            if tier == RiskTier.T2:
                if self.has_session_grant(tool_name) and not self._tainted:
                    return False, "session_granted"
                return True, "t2_consequential"
            # RiskTier.T3 always requires exact phrase approval
            return True, "t3_destructive"


class PendingApprovalManager:
    """
    Holds at most one interactive pending T1+/T2/T3 approval waiting for
    voice / typed confirmation without blocking background threads.
    """

    APPROVAL_TTL_SECONDS = 90.0

    def __init__(self):
        self._lock = threading.RLock()
        self._tool_name: str = ""
        self._params: Dict[str, Any] = {}
        self._tier: RiskTier = RiskTier.T0
        self._prompt: str = ""
        self._exact_phrase: str = ""
        self._created_at: float = 0.0
        self._spoken_at: float = 0.0
        self._seq: int = 0
        self._window_seq: int = -1
        self._callback: Optional[Callable[[], Any]] = None

    def request(
        self,
        tool_name: str,
        params: Dict[str, Any],
        tier: RiskTier,
        reason: str,
        callback: Callable[[], Any],
    ) -> Dict[str, Any]:
        verb = required_approval_verb(tool_name)
        exact_phrase = f"yes, {verb} it" if tier >= RiskTier.T3 else ""
        summary = self._describe_action(tool_name, params)

        if tier >= RiskTier.T3:
            prompt = (
                f"High-risk action ({tier.label}): {summary}. "
                f"Say '{exact_phrase}' to confirm, or anything else to cancel."
            )
        elif tool_name == "shell_run":
            prompt = (
                f"Shell command ({tier.label}) needs approval: {summary}. "
                "Say 'yes' to run once, or 'no' to cancel."
            )
        else:
            prompt = (
                f"Approval needed ({tier.label}, {reason}): {summary}. "
                "Say 'yes' to run, 'yes for session' to allow this session, or 'no' to cancel."
            )

        with self._lock:
            self._tool_name = tool_name
            self._params = dict(params or {})
            self._tier = tier
            self._prompt = prompt
            self._exact_phrase = exact_phrase
            self._created_at = time.monotonic()
            self._spoken_at = 0.0
            self._seq += 1
            self._window_seq = -1
            self._callback = callback

        return {
            "status": "approval_required",
            "tier": tier.label,
            "tool": tool_name,
            "reason": reason,
            "exact_phrase": exact_phrase,
            "response": prompt,
        }

    @staticmethod
    def _describe_action(tool_name: str, params: Dict[str, Any]) -> str:
        if tool_name == "shell_run":
            return f"run command `{params.get('command', '')}`"
        if tool_name == "file_delete":
            return f"delete `{params.get('path', params.get('file_path', ''))}`"
        if tool_name in ("create_file", "file_write"):
            return f"write `{params.get('filename', params.get('path', 'file'))}`"
        return f"{tool_name}"

    def is_active(self) -> bool:
        with self._lock:
            if not self._tool_name:
                return False
            if (time.monotonic() - self._created_at) > self.APPROVAL_TTL_SECONDS:
                self._clear_locked()
                return False
            return True

    def ensure_post_tts_window(self, window_seconds: float = 20.0) -> Optional[float]:
        with self._lock:
            if not self.is_active():
                return None
            if self._window_seq != self._seq:
                self._window_seq = self._seq
                self._spoken_at = time.monotonic()
            rem = window_seconds - (time.monotonic() - self._spoken_at)
            return rem if rem > 0.25 else None

    def is_echo_of_question(self, text: str) -> bool:
        with self._lock:
            q = self._prompt.lower()
        tl = (text or "").strip().lower()
        if not tl or not q:
            return False
        if SequenceMatcher(None, tl, q).ratio() >= 0.65:
            return True
        if "to confirm, or anything else to cancel" in tl:
            return True
        return False

    def handle_answer(self, user_input: str, policy: Optional[PolicyState] = None) -> Dict[str, Any]:
        norm = re.sub(r"[^a-z0-9\s]", "", (user_input or "").lower()).strip()
        norm = re.sub(r"\s+", " ", norm)

        with self._lock:
            if not self.is_active():
                return {"status": "error", "response": "No pending approval."}
            tool = self._tool_name
            tier = self._tier
            exact = re.sub(r"[^a-z0-9\s]", "", self._exact_phrase.lower()).strip()
            cb = self._callback
            params = dict(self._params)

            approved = False
            grant_sess = False
            if tier >= RiskTier.T3:
                approved = (norm == exact)
            else:
                if norm in ("yes for session", "yes allow for session", "allow for session", "always yes"):
                    approved = True
                    grant_sess = tool not in NO_SESSION_GRANT_TOOLS
                elif norm in ("yes", "yeah", "yep", "sure", "ok", "okay", "confirm", "approve", "do it", "go ahead"):
                    approved = True

            self._clear_locked()

        if not approved:
            try:
                from Brain.action_log import get_action_log
                get_action_log().record(tool, params, tier.label, "rejected", "Cancelled by user")
            except Exception:
                pass
            return {"status": "cancelled", "tool": tool, "tier": tier.label, "response": f"Cancelled {tool}."}

        if grant_sess and policy is not None:
            policy.grant_session(tool)

        try:
            res = cb() if cb else None
            if isinstance(res, dict):
                out = dict(res)
                out.setdefault("status", "success")
                out.setdefault("tool", tool)
                out.setdefault("tier", tier.label)
                return out
            return {
                "status": "success",
                "tool": tool,
                "tier": tier.label,
                "result": res,
                "response": res if isinstance(res, str) and res else f"Approved and executed {tool}.",
            }
        except Exception as exc:
            return {"status": "error", "tool": tool, "tier": tier.label, "error": str(exc), "response": f"Failed: {exc}"}

    def reset(self) -> None:
        with self._lock:
            self._clear_locked()

    def _clear_locked(self) -> None:
        self._tool_name = ""
        self._params = {}
        self._tier = RiskTier.T0
        self._prompt = ""
        self._exact_phrase = ""
        self._created_at = 0.0
        self._spoken_at = 0.0
        self._callback = None


def format_dry_run(tool_name: str, params: Optional[Dict[str, Any]] = None, policy: Optional[PolicyState] = None) -> Dict[str, Any]:
    """Return dry-run inspection metadata without executing the tool."""
    tier, reason = get_tool_tier(tool_name, params)
    pol = policy or get_policy_state()
    needs, app_reason = pol.needs_approval(tool_name, tier)
    verb = required_approval_verb(tool_name)
    if not needs:
        app_desc = "no approval needed"
    elif tier >= RiskTier.T3:
        app_desc = f"requires exact confirmation 'yes, {verb} it'"
    elif tool_name == "shell_run":
        app_desc = "requires one-time 'yes' approval (no session grant)"
    else:
        app_desc = f"requires 'yes' approval ({app_reason})"

    summary = f"Dry run: tool `{tool_name}` | tier {tier.label} ({reason}) | {app_desc}. Nothing executed."
    return {
        "status": "dry_run",
        "tool": tool_name,
        "tier": tier.label,
        "needs_approval": needs,
        "approval_requirement": app_desc,
        "response": summary,
    }


_policy_state: Optional[PolicyState] = None
_approval_mgr: Optional[PendingApprovalManager] = None
_singleton_lock = threading.Lock()


def get_policy_state() -> PolicyState:
    global _policy_state
    with _singleton_lock:
        if _policy_state is None:
            _policy_state = PolicyState()
        return _policy_state


def get_approval_manager() -> PendingApprovalManager:
    global _approval_mgr
    with _singleton_lock:
        if _approval_mgr is None:
            _approval_mgr = PendingApprovalManager()
        return _approval_mgr

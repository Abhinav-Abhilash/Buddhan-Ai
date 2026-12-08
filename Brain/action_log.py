"""
SQLite Action Audit Log for BUDDHA (Stage 1).

Stores every tool / agent execution (timestamp, tool, masked args, tier,
status, result summary, model used, duration) in DATA/buddha_safety.db.
- Redacts secrets, tokens, card numbers, and email bodies before persisting.
- Preserves full command text for `shell_run` per explicit audit policy.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_DB_PATH = os.path.join(_ROOT_DIR, "DATA", "buddha_safety.db")

_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED:private_key]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "[REDACTED:api_key]"),
    (re.compile(r"\bAQ\.[0-9A-Za-z\-_.]{20,}\b"), "[REDACTED:api_key]"),
    (re.compile(r"\bsk-(?:proj-|or-v1-)?[0-9A-Za-z\-_]{20,}\b"), "[REDACTED:api_key]"),
    (re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}\b"), "[REDACTED:token]"),
    (re.compile(r"\bgithub_pat_[0-9A-Za-z_]{20,}\b"), "[REDACTED:token]"),
    (re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{30,}\b"), "[REDACTED:bot_token]"),
    (re.compile(r"(?i)\b(bearer|token|apikey|api_key|password|secret)\s*[:=]\s*['\"]?[^\s'\"]{6,}"), r"\1=[REDACTED:secret]"),
    (re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^/\s:@]+:[^@\s]+@[^\s]+", re.I), "[REDACTED:db_url]"),
    (re.compile(r"\b(?:\d[ -]*?){13,19}\b"), "[REDACTED:card]"),
)


def mask_sensitive_text(text: str) -> str:
    """Mask secrets, tokens, DB URLs, private keys, and card numbers."""
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def mask_args(tool_name: str, params: Optional[Dict[str, Any]]) -> str:
    """Serialize tool args for action logging, masking sensitive values."""
    if not params:
        return "{}"
    if tool_name == "shell_run":
        # Explicit requirement: log the full command for shell_run
        return json.dumps({"command": str(params.get("command", ""))}, ensure_ascii=False)

    masked: Dict[str, Any] = {}
    for k, v in params.items():
        kl = str(k).lower()
        if kl in ("body", "password", "token", "secret", "api_key", "key"):
            masked[k] = f"[MASKED:{kl}]"
        elif isinstance(v, str):
            masked[k] = mask_sensitive_text(v[:300])
        else:
            masked[k] = v
    return json.dumps(masked, ensure_ascii=False, default=str)


class ActionLog:
    """Thread-safe SQLite action audit log."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or os.getenv("BUDDHA_SAFETY_DB", _DEFAULT_DB_PATH)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    masked_args TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result TEXT NOT NULL,
                    model_used TEXT DEFAULT '',
                    duration_ms INTEGER DEFAULT 0
                );
                """
            )
            self._conn.commit()

    def record(
        self,
        tool: str,
        params: Optional[Dict[str, Any]],
        tier: str,
        status: str,
        result: Any = "",
        model_used: str = "",
        duration_ms: int = 0,
    ) -> int:
        ts = datetime.now().isoformat(timespec="seconds")
        args_json = mask_args(tool, params)
        res_str = mask_sensitive_text(str(result or ""))[:500]
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO action_log (timestamp, tool, masked_args, tier, status, result, model_used, duration_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, tool, args_json, str(tier), str(status), res_str, str(model_used or ""), int(duration_ms)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def recent(self, limit: int = 10, tool_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if tool_filter:
                rows = self._conn.execute(
                    "SELECT * FROM action_log WHERE tool LIKE ? ORDER BY id DESC LIMIT ?",
                    (f"%{tool_filter}%", max(1, int(limit))),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM action_log ORDER BY id DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            return [dict(r) for r in rows]

    def format_recent_summary(self, limit: int = 5) -> str:
        items = self.recent(limit=limit)
        if not items:
            return "I haven't recorded any actions yet."
        lines = []
        for row in items:
            model_note = f" [{row['model_used']}]" if row.get("model_used") else ""
            lines.append(
                f"{row['timestamp']}: {row['tool']} ({row['tier']}, {row['status']}){model_note} -> {row['result'][:100]}"
            )
        return "Recent actions:\n" + "\n".join(lines)

    def did_email_send(self) -> str:
        """Check audit log + outbox for recent email draft/send outcomes."""
        rows = self.recent(limit=25, tool_filter="gmail") + self.recent(limit=25, tool_filter="email")
        rows.sort(key=lambda r: r["id"], reverse=True)
        for row in rows:
            t = row["tool"]
            st = row["status"]
            if t in ("gmail_send", "gmail_send_draft") and st == "success":
                return f"Yes, an email was sent at {row['timestamp']} via {t}."
            if t in ("gmail_send", "gmail_send_draft", "draft_email_flow") and st == "queued_outbox":
                return f"No, it was queued in your Approval Outbox at {row['timestamp']} and has not been sent."
            if t == "draft_email_flow" and "sent" in row["result"].lower() and st == "success":
                return f"Yes, an email draft was confirmed and sent at {row['timestamp']}."
        return "No email send is recorded in recent actions. Drafts are never sent automatically."

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


_action_log_instance: Optional[ActionLog] = None
_action_log_lock = threading.Lock()


def get_action_log() -> ActionLog:
    global _action_log_instance
    with _action_log_lock:
        if _action_log_instance is None:
            _action_log_instance = ActionLog()
        return _action_log_instance

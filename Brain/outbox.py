"""
Persistent SQLite Approval Outbox for BUDDHA (Stage 2).

Every action that sends, posts, or deletes externally/destructively
(Gmail send, WhatsApp send, file delete, Drive delete, n8n/webhook post)
queues here as `pending` and NEVER executes without explicit user approval.

Commands:
- "show outbox"
- "approve <id>"
- "approve all"  (reads pending count first and asks for confirmation)
- "reject <id>"
- "edit <id>"    (inline or 1-turn follow-up)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any, Callable, Dict, List, Optional, Tuple

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_DB_PATH = os.path.join(_ROOT_DIR, "DATA", "buddha_safety.db")

# Tools routed unconditionally through the Approval Outbox
OUTBOX_REQUIRED_TOOLS = {
    "gmail_send",
    "gmail_send_draft",
    "gmail_delete_draft",
    "send_whatsapp",
    "whatsapp_chat",
    "file_delete",
    "drive_delete_file",
    "webhook_post",
    "send_to_n8n",
}


def build_irreversible_confirm_prompt(tool_name: str, target: str, payload: Optional[Dict[str, Any]] = None) -> str:
    """Co-founder single confirmation prompt explaining action + why irreversible + ask yes/no."""
    p = payload or {}
    t = (target or tool_name).strip()
    if tool_name in ("send_whatsapp", "whatsapp_chat"):
        msg_preview = str(p.get("message") or "").strip()[:80]
        what = f"I'll send \"{msg_preview}\" to {t} on WhatsApp." if msg_preview else f"I'll message {t} on WhatsApp."
        return f"{what} That can't be unsent once it's read. Shall I send it?"
    if tool_name in ("gmail_send", "gmail_send_draft"):
        subj = str(p.get("subject") or "").strip()[:60]
        what = f"I'll send the email '{subj}' to {t}." if subj else f"I'll send the email to {t}."
        return f"{what} That can't be unsent once it's read. Shall I send it?"
    if tool_name in ("webhook_post", "send_to_n8n"):
        return f"I'll post that request to {t}. That can't be unsent once it's read. Shall I send it?"
    if tool_name in ("file_delete", "drive_delete_file", "gmail_delete_draft"):
        return f"I'll delete {t}. Once purged it can't be restored automatically. Shall I delete it?"
    return f"I'll run {tool_name} on {t}. That can't be unsent once it's read. Shall I send it?"


def format_failure_line(tool_name: str, error: Exception | str) -> str:
    """Short honest co-founder failure message with zero apologies."""
    err_s = re.sub(r"^(?:sorry[,\s]*)", "", str(error or "").strip(), flags=re.I)
    low = err_s.lower()
    if tool_name in ("send_whatsapp", "whatsapp_chat"):
        if any(k in low for k in ("login", "qr", "not open", "closed", "target", "browser", "playwright", "timeout")):
            return "That didn't send. WhatsApp isn't open."
        return f"That didn't send. {err_s}".rstrip(".") + "."
    if tool_name in ("gmail_send", "gmail_send_draft"):
        return f"That email didn't send. {err_s}".rstrip(".") + "."
    if tool_name in ("file_delete", "drive_delete_file", "gmail_delete_draft"):
        return f"That didn't delete. {err_s}".rstrip(".") + "."
    return err_s or f"{tool_name} failed."


class ApprovalOutbox:
    """Thread-safe persistent SQLite approval queue."""

    FOLLOWUP_TTL_SECONDS = 90.0

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or os.getenv("BUDDHA_SAFETY_DB", _DEFAULT_DB_PATH)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._followup_mode: str = ""  # "" | "approve_all" | "edit"
        self._followup_item_id: int = 0
        self._followup_prompt: str = ""
        self._followup_at: float = 0.0
        self._spoken_at: float = 0.0
        self._seq: int = 0
        self._window_seq: int = -1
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
                CREATE TABLE IF NOT EXISTS outbox_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    target TEXT NOT NULL,
                    subject TEXT DEFAULT '',
                    preview TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    result TEXT DEFAULT '',
                    draft_ref TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def enqueue(
        self,
        kind: str,
        tool: str,
        target: str,
        payload: Dict[str, Any],
        tier: str = "T2",
        subject: str = "",
        preview: str = "",
        draft_ref: str = "",
    ) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        safe_preview = (preview or subject or target or tool)[:180]
        p_json = json.dumps(payload or {}, ensure_ascii=False, default=str)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO outbox_items
                    (kind, tool, target, subject, preview, payload_json, tier, status, result, draft_ref, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?, ?)
                """,
                (kind, tool, target or "", subject or "", safe_preview, p_json, tier, draft_ref or "", now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def upsert_email_draft(
        self,
        draft_ref: str,
        to_email: str,
        subject: str,
        body: str,
        cc: str = "",
        bcc: str = "",
    ) -> int:
        """Register or update a drafted email in Outbox as pending (never auto-sent)."""
        now = datetime.now().isoformat(timespec="seconds")
        first_line = next((ln.strip() for ln in (body or "").splitlines() if ln.strip()), "")
        preview = f"Subject: {subject} | {first_line[:90]}"
        payload = {
            "draft_id": draft_ref,
            "to": to_email,
            "subject": subject,
            "body": body,
            "cc": cc,
            "bcc": bcc,
        }
        p_json = json.dumps(payload, ensure_ascii=False)
        ref = draft_ref or f"local:{to_email}:{subject[:40]}"

        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM outbox_items WHERE draft_ref = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
                (ref,),
            ).fetchone()
            if existing:
                oid = int(existing["id"])
                self._conn.execute(
                    """
                    UPDATE outbox_items
                    SET target = ?, subject = ?, preview = ?, payload_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (to_email, subject, preview[:180], p_json, now, oid),
                )
                self._conn.commit()
                return oid

        return self.enqueue(
            kind="email_draft",
            tool="gmail_send_draft" if draft_ref else "gmail_send",
            target=to_email,
            payload=payload,
            tier="T2",
            subject=subject,
            preview=preview,
            draft_ref=ref,
        )

    def mark_draft_ref_status(self, draft_ref: str, status: str, result: str = "") -> None:
        if not draft_ref:
            return
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "UPDATE outbox_items SET status = ?, result = ?, updated_at = ? WHERE draft_ref = ? AND status IN ('pending', 'approved')",
                (status, result[:300], now, draft_ref),
            )
            self._conn.commit()

    def get_item(self, item_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM outbox_items WHERE id = ?", (int(item_id),)).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["payload"] = json.loads(d["payload_json"])
            except Exception:
                d["payload"] = {}
            return d

    def list_items(self, status: Optional[str] = "pending") -> List[Dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM outbox_items WHERE status = ? ORDER BY id ASC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM outbox_items ORDER BY id DESC LIMIT 25").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["payload"] = json.loads(d["payload_json"])
                except Exception:
                    d["payload"] = {}
                out.append(d)
            return out

    def format_outbox(self) -> str:
        pending = self.list_items(status="pending")
        if not pending:
            return "Your approval outbox is empty. Nothing is pending."
        lines = [f"Outbox ({len(pending)} pending):"]
        for it in pending:
            lines.append(f"#{it['id']} [{it['tier']}] {it['kind']} -> {it['target']} | {it['preview'][:80]}")
        lines.append("Say 'approve <number>', 'approve all', 'edit <number>', or 'reject <number>'.")
        return "\n".join(lines)

    def _set_status(self, item_id: int, status: str, result: str = "") -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "UPDATE outbox_items SET status = ?, result = ?, updated_at = ? WHERE id = ?",
                (status, str(result or "")[:400], now, int(item_id)),
            )
            self._conn.commit()

    def reject(self, item_id: int) -> Dict[str, Any]:
        it = self.get_item(item_id)
        if not it:
            return {"status": "error", "response": f"Outbox item #{item_id} not found."}
        if it["status"] != "pending":
            return {"status": "error", "response": f"Outbox item #{item_id} is already {it['status']}."}
        self._set_status(item_id, "rejected", "Rejected by user")
        return {"status": "success", "id": item_id, "response": f"Rejected outbox item #{item_id} ({it['kind']})."}

    def edit_item(self, item_id: int, new_text: str) -> Dict[str, Any]:
        it = self.get_item(item_id)
        if not it:
            return {"status": "error", "response": f"Outbox item #{item_id} not found."}
        if it["status"] != "pending":
            return {"status": "error", "response": f"Outbox item #{item_id} is {it['status']} and cannot be edited."}

        payload = dict(it.get("payload") or {})
        kind = it["kind"]
        new_val = (new_text or "").strip()
        if not new_val:
            return {"status": "error", "response": "No replacement text provided."}

        if kind in ("whatsapp_send", "send_whatsapp"):
            payload["message"] = new_val
            if "user_input" in payload and "saying" in str(payload["user_input"]).lower():
                prefix = payload["user_input"].split("saying", 1)[0]
                payload["user_input"] = f"{prefix}saying {new_val}"
            preview = new_val[:120]
        elif kind in ("email_draft", "gmail_send", "gmail_send_draft"):
            if new_val.lower().startswith("subject:"):
                subj = new_val.split(":", 1)[1].strip()
                payload["subject"] = subj
                preview = f"Subject: {subj}"
            else:
                payload["body"] = new_val
                preview = f"Subject: {payload.get('subject', it.get('subject', ''))} | {new_val[:80]}"
        else:
            payload["text"] = new_val
            preview = new_val[:120]

        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "UPDATE outbox_items SET subject = ?, preview = ?, payload_json = ?, updated_at = ? WHERE id = ?",
                (str(payload.get("subject", it.get("subject", ""))), preview[:180], json.dumps(payload, ensure_ascii=False), now, int(item_id)),
            )
            self._conn.commit()
        return {"status": "success", "id": item_id, "response": f"Updated outbox item #{item_id}. Say 'approve {item_id}' when ready."}

    def _default_execute(self, item: Dict[str, Any]) -> str:
        tool = item["tool"]
        payload = dict(item.get("payload") or {})

        if tool == "gmail_send_draft" or (item["kind"] == "email_draft" and payload.get("draft_id")):
            from Brain.google_workspace_client import get_google_client
            did = payload.get("draft_id", "")
            client = get_google_client()
            res = client.send_draft(did)
            if res.get("status") != "success":
                raise RuntimeError(res.get("error", "Failed sending Gmail draft"))
            return f"Sent Gmail draft {did} to {payload.get('to', item['target'])}."

        if tool == "gmail_send":
            from Brain.tools_registry import get_registry
            return str(get_registry().execute("gmail_send", payload, approved=True))

        if tool in ("send_whatsapp", "whatsapp_chat"):
            from Agents.WhatsApp_Agent.agent import get_whatsapp_agent
            agent = get_whatsapp_agent()
            user_text = payload.get("user_input") or f"whatsapp {item['target']} saying {payload.get('message', '')}"
            pre_parsed = {k: v for k, v in payload.items() if k != "user_input"}
            ares = agent.process(user_text, pre_parsed=pre_parsed)
            if not ares.get("success"):
                raise RuntimeError(ares.get("response", "WhatsApp agent failed"))
            return str(ares.get("response", "WhatsApp action completed."))

        if tool == "file_delete":
            from Brain.tools_registry import get_registry
            return str(get_registry().execute("file_delete", payload, approved=True))

        if tool == "drive_delete_file":
            from Brain.google_workspace_client import get_google_client
            res = get_google_client().drive_delete_file(payload.get("file_id", payload.get("fileId", "")))
            if res.get("status") != "success":
                raise RuntimeError(res.get("error", "Drive delete failed"))
            return f"Trashed Drive file {item['target']}."

        if tool == "gmail_delete_draft":
            from Brain.google_workspace_client import get_google_client
            res = get_google_client().delete_draft(payload.get("draft_id", payload.get("draftId", "")))
            if res.get("status") != "success":
                raise RuntimeError(res.get("error", "Delete draft failed"))
            return f"Deleted Gmail draft {item['target']}."

        from Brain.tools_registry import get_registry
        return str(get_registry().execute(tool, payload, approved=True))

    def approve(self, item_id: int, executor: Optional[Callable[[Dict[str, Any]], str]] = None) -> Dict[str, Any]:
        it = self.get_item(item_id)
        if not it:
            return {"status": "error", "response": f"Outbox item #{item_id} not found."}
        if it["status"] != "pending":
            return {"status": "error", "response": f"Outbox item #{item_id} is already {it['status']}."}

        self._set_status(item_id, "approved", "Approved; executing")
        fn = executor or self._default_execute
        try:
            res_msg = fn(it)
            self._set_status(item_id, "done", res_msg)
            try:
                from Brain.action_log import get_action_log
                get_action_log().record(it["tool"], it.get("payload"), it["tier"], "success", res_msg)
            except Exception:
                pass
            return {"status": "success", "id": item_id, "result": res_msg, "response": f"Approved #{item_id}: {res_msg}"}
        except Exception as exc:
            self._set_status(item_id, "rejected", f"Failed: {exc}")
            try:
                from Brain.action_log import get_action_log
                get_action_log().record(it["tool"], it.get("payload"), it["tier"], "error", str(exc))
            except Exception:
                pass
            short_err = format_failure_line(it["tool"], exc)
            return {"status": "error", "id": item_id, "error": short_err, "response": short_err}

    def request_confirm_item(self, item_id: int, prompt: str) -> None:
        """Activate 1-turn Outbox confirmation prompt expecting yes/no for item_id."""
        with self._lock:
            self._followup_mode = "confirm_item"
            self._followup_item_id = int(item_id)
            self._followup_prompt = prompt
            self._followup_at = time.monotonic()
            self._spoken_at = 0.0
            self._seq += 1
            self._window_seq = -1

    def get_followup_mode(self) -> str:
        with self._lock:
            return self._followup_mode if self.is_followup_active() else ""

    # ── Multi-turn confirmation for "approve all" & "edit <id>" ─────────────

    def request_approve_all(self) -> Dict[str, Any]:
        pending = self.list_items(status="pending")
        if not pending:
            return {"status": "success", "response": "Your outbox has 0 pending items."}
        prompt = (
            f"You have {len(pending)} pending item(s) in your outbox. "
            "Say 'yes, approve all' to execute them, or 'no' to cancel."
        )
        with self._lock:
            self._followup_mode = "approve_all"
            self._followup_item_id = 0
            self._followup_prompt = prompt
            self._followup_at = time.monotonic()
            self._spoken_at = 0.0
            self._seq += 1
            self._window_seq = -1
        return {"status": "confirmation_required", "count": len(pending), "response": prompt}

    def request_edit(self, item_id: int, inline_text: str = "") -> Dict[str, Any]:
        it = self.get_item(item_id)
        if not it:
            return {"status": "error", "response": f"Outbox item #{item_id} not found."}
        if it["status"] != "pending":
            return {"status": "error", "response": f"Outbox item #{item_id} is {it['status']}."}
        if inline_text.strip():
            return self.edit_item(item_id, inline_text.strip())

        prompt = f"What should the new content for outbox item #{item_id} ({it['kind']} to {it['target']}) be?"
        with self._lock:
            self._followup_mode = "edit"
            self._followup_item_id = int(item_id)
            self._followup_prompt = prompt
            self._followup_at = time.monotonic()
            self._spoken_at = 0.0
            self._seq += 1
            self._window_seq = -1
        return {"status": "edit_prompt", "id": item_id, "response": prompt}

    def is_followup_active(self) -> bool:
        with self._lock:
            if not self._followup_mode:
                return False
            if (time.monotonic() - self._followup_at) > self.FOLLOWUP_TTL_SECONDS:
                self._clear_followup_locked()
                return False
            return True

    def ensure_post_tts_window(self, window_seconds: float = 20.0) -> Optional[float]:
        with self._lock:
            if not self.is_followup_active():
                return None
            if self._window_seq != self._seq:
                self._window_seq = self._seq
                self._spoken_at = time.monotonic()
            rem = window_seconds - (time.monotonic() - self._spoken_at)
            return rem if rem > 0.25 else None

    def is_echo_of_question(self, text: str) -> bool:
        with self._lock:
            q = self._followup_prompt.lower()
        tl = (text or "").strip().lower()
        if not tl or not q:
            return False
        return SequenceMatcher(None, tl, q).ratio() >= 0.65

    def handle_followup(
        self,
        user_input: str,
        executor: Optional[Callable[[Dict[str, Any]], str]] = None,
    ) -> Dict[str, Any]:
        text = (user_input or "").strip()
        norm = re.sub(r"[^a-z0-9\s]", "", text.lower()).strip()
        norm = re.sub(r"\s+", " ", norm)

        with self._lock:
            if not self.is_followup_active():
                return {"status": "error", "response": "No pending outbox prompt."}
            mode = self._followup_mode
            item_id = self._followup_item_id
            self._clear_followup_locked()

        if mode == "confirm_item":
            if norm in ("yes", "yes send it", "send it", "yes delete it", "delete it", "go ahead", "do it", "confirm", "yeah", "yep"):
                app_res = self.approve(item_id, executor=executor)
                if app_res.get("status") == "success":
                    return {
                        "status": "success",
                        "id": item_id,
                        "result": app_res.get("result", ""),
                        "response": "Done.",
                    }
                return app_res
            self.reject(item_id)
            return {"status": "cancelled", "id": item_id, "response": "Cancelled."}

        if mode == "approve_all":
            if norm in ("yes approve all", "yes"):
                pending = self.list_items(status="pending")
                results = []
                ok_count = 0
                for it in pending:
                    r = self.approve(it["id"], executor=executor)
                    if r.get("status") == "success":
                        ok_count += 1
                    results.append(r.get("response", ""))
                return {
                    "status": "success",
                    "approved_count": ok_count,
                    "total": len(pending),
                    "response": f"Executed {ok_count} of {len(pending)} outbox item(s).",
                }
            return {"status": "cancelled", "response": "Cancelled approve all. Items remain pending in outbox."}

        if mode == "edit":
            if norm in ("cancel", "never mind", "stop"):
                return {"status": "cancelled", "response": f"Cancelled edit for outbox item #{item_id}."}
            return self.edit_item(item_id, text)

        return {"status": "error", "response": "Unknown outbox follow-up state."}

    def reset_followup(self) -> None:
        with self._lock:
            self._clear_followup_locked()

    def _clear_followup_locked(self) -> None:
        self._followup_mode = ""
        self._followup_item_id = 0
        self._followup_prompt = ""
        self._followup_at = 0.0
        self._spoken_at = 0.0

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


_outbox_instance: Optional[ApprovalOutbox] = None
_outbox_lock = threading.Lock()


def get_outbox() -> ApprovalOutbox:
    global _outbox_instance
    with _outbox_lock:
        if _outbox_instance is None:
            _outbox_instance = ApprovalOutbox()
        return _outbox_instance

"""
Stage 6 — SQLite FTS5 Memory, Conversation Search, Clipboard History & Personas.

Stores all Stage 6 data in dedicated `DATA/buddha_memory_fts.db` (keeping the
legacy `DATA/buddha_memory.db` untouched). No vector DB or heavy local models.

Features:
- Reviewable memory candidates extracted via one `standard`-tier cloud call:
  pending -> approved ("keep <id>") or rejected ("forget <id>").
- ONLY approved memories enter LLM prompts (via `memories_fts` FTS5 search).
- Hard filter blocks passwords, ID numbers, and card numbers from extraction
  and clipboard history.
- `conversations_fts` for `"what did we talk about yesterday / about X?"`.
- `clipboard_history` + `clipboard_fts` (text-only, max 500 items, secret-filtered)
  for `"what did I copy about X?"`.
- Switchable personas stored as small `.md` files in `personas/`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = _PROJECT_ROOT / "DATA" / "buddha_memory_fts.db"
_PERSONAS_DIR = _PROJECT_ROOT / "personas"

_MAX_CLIPBOARD_ITEMS = 500


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# Sensitive patterns that must NEVER enter memory_candidates, memories_fts, or clipboard_history
_SENSITIVE_KEYWORDS = (
    "password",
    "passcode",
    "pin code",
    "secret key",
    "private key",
    "api key",
    "api_key",
    "seed phrase",
    "recovery phrase",
    "cvv",
    "credit card",
    "debit card",
    "card number",
    "aadhaar",
    "aadhar",
    "passport number",
    "social security",
    "ssn",
    "bank account",
    "ifsc",
    "bearer ",
)

_SENSITIVE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
    re.compile(r"\b(?:password|passwd|pwd|passcode|pin|secret|token)\s*[:=]\s*\S+", re.I),
    # 13-19 digit payment cards (optionally separated by spaces/dashes)
    re.compile(r"(?<!\d)(?:\d[ -]*?){13,19}(?!\d)"),
    # US SSN ###-##-####
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    # India PAN AAAAA9999A
    re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"),
    # India Aadhaar 12 digits grouped #### #### #### or ############
    re.compile(r"\b\d{4}[\s-]\d{4}[\s-]\d{4}\b"),
)


def contains_sensitive_memory_data(text: str) -> bool:
    """Return True if text appears to contain a password, secret key, ID number, or card number."""
    if not text:
        return False
    low = text.lower()
    if any(kw in low for kw in _SENSITIVE_KEYWORDS):
        return True
    for pat in _SENSITIVE_PATTERNS:
        m = pat.search(text)
        if m:
            # Guard the 13-19 digit pattern so long words/timestamps don't false-positive
            matched = m.group(0)
            digits_only = re.sub(r"\D", "", matched)
            if pat.pattern.startswith("(?<!\\d)") and not (13 <= len(digits_only) <= 19):
                continue
            return True
    return False


def _fts_query_terms(text: str) -> str:
    """Sanitize natural language into a safe SQLite FTS5 query string."""
    stopwords = {
        "the", "and", "for", "with", "about", "what", "did", "we", "you", "i",
        "talk", "spoke", "discuss", "discussed", "yesterday", "today", "copy",
        "copied", "clipboard", "my", "me", "is", "was", "are", "were", "in",
        "on", "to", "of", "a", "an", "please", "buddha", "hey",
    }
    tokens = re.findall(r"[A-Za-z0-9_]+", (text or "").lower())
    filtered = [t for t in tokens if len(t) >= 2 and t not in stopwords]
    if not filtered:
        filtered = [t for t in tokens if len(t) >= 2]
    if not filtered:
        return ""
    return " OR ".join(f'"{t}"' for t in filtered[:8])


def _read_system_clipboard() -> str:
    """Read current Windows/desktop clipboard text safely without UI prompts."""
    try:
        import pyperclip  # type: ignore

        val = pyperclip.paste()
        return val if isinstance(val, str) else ""
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes

            CF_UNICODETEXT = 13
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            if not user32.OpenClipboard(None):
                return ""
            try:
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return ""
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return ""
                try:
                    return ctypes.wstring_at(ptr) or ""
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        except Exception:
            return ""
    return ""


class FTSMemoryStore:
    """SQLite FTS5 store for reviewable facts, conversations, clipboard history, and personas."""

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
        personas_dir: Optional[Path | str] = None,
    ):
        env_db = os.getenv("BUDDHA_MEMORY_FTS_DB", "").strip()
        resolved = Path(db_path) if db_path else (Path(env_db) if env_db else _DEFAULT_DB_PATH)
        self.db_path = resolved
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.personas_dir = Path(personas_dir) if personas_dir else _PERSONAS_DIR

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._watcher_stop = threading.Event()
        self._watcher_thread: Optional[threading.Thread] = None
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    source TEXT DEFAULT 'conversation',
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT DEFAULT ''
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    candidate_id UNINDEXED,
                    category,
                    key,
                    value
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_input TEXT NOT NULL,
                    assistant_response TEXT NOT NULL,
                    intent TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    day_key TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS conversations_fts USING fts5(
                    conv_id UNINDEXED,
                    user_input,
                    assistant_response,
                    day_key
                );

                CREATE TABLE IF NOT EXISTS clipboard_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS clipboard_fts USING fts5(
                    clip_id UNINDEXED,
                    content
                );

                CREATE TABLE IF NOT EXISTS meta (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        self.stop_clipboard_watcher()
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ── Durable Memory Candidates + FTS5 Review Queue ───────────────────

    def add_memory_candidate(
        self,
        category: str,
        key: str,
        value: str,
        source: str = "conversation",
    ) -> Optional[int]:
        """Queue a candidate durable fact for review (never auto-approved)."""
        cat = (category or "fact").strip()[:40]
        k = (key or "").strip()[:120]
        v = (value or "").strip()[:400]
        if not k or not v:
            return None
        if contains_sensitive_memory_data(f"{k}: {v}"):
            return None

        with self._lock:
            existing = self._conn.execute(
                """
                SELECT id FROM memory_candidates
                WHERE LOWER(key) = LOWER(?) AND LOWER(value) = LOWER(?)
                  AND status IN ('pending', 'approved')
                LIMIT 1
                """,
                (k, v),
            ).fetchone()
            if existing:
                return None

            cur = self._conn.execute(
                """
                INSERT INTO memory_candidates (category, key, value, status, source, created_at)
                VALUES (?, ?, ?, 'pending', ?, ?)
                """,
                (cat, k, v, source, _now_iso()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def extract_candidate_facts(
        self,
        user_input: str,
        assistant_response: str = "",
    ) -> List[Dict[str, Any]]:
        """Run one `standard`-tier cloud call to extract durable facts into the review queue."""
        text = (user_input or "").strip()
        if len(text) < 8:
            return []
        if contains_sensitive_memory_data(text):
            return []

        try:
            from Brain.guards import CloudGuard
            from Brain.router import get_model_router

            safe_user, _ = CloudGuard.sanitize_for_cloud(text)
            safe_reply, _ = CloudGuard.sanitize_for_cloud((assistant_response or "")[:400])

            prompt = (
                "Extract ONLY durable personal facts, preferences, deadlines, or names/projects "
                "worth remembering long-term. Return ONLY a JSON array of objects with keys "
                '{"category": "preference|deadline|person|project|fact", "key": "...", "value": "..."}. '
                "NEVER extract passwords, OTPs, API keys, card numbers, ID numbers, Aadhaar, PAN, SSN, or transient chatter. "
                "If nothing durable exists, return []."
            )
            messages = [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"User: {safe_user}\nAssistant: {safe_reply}"},
            ]
            resp = get_model_router().chat(
                messages=messages,
                task_type="memory_extract",
                temperature=0.1,
                max_tokens=300,
            )
            if not resp or resp.error or not resp.content:
                return []

            raw = resp.content.strip()
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()
            m_arr = re.search(r"\[.*\]", raw, flags=re.S)
            if m_arr:
                raw = m_arr.group(0)
            items = json.loads(raw)
            if not isinstance(items, list):
                return []
        except Exception:
            return []

        created: List[Dict[str, Any]] = []
        for item in items[:5]:
            if not isinstance(item, dict):
                continue
            cat = str(item.get("category", "fact")).strip()
            k = str(item.get("key", "")).strip()
            v = str(item.get("value", "")).strip()
            cid = self.add_memory_candidate(cat, k, v, source="llm_extract")
            if cid is not None:
                created.append({"id": cid, "category": cat, "key": k, "value": v})
        return created

    def list_new_memories(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, category, key, value, source, created_at
                FROM memory_candidates
                WHERE status = 'pending'
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def format_new_memories(self, limit: int = 20) -> str:
        items = self.list_new_memories(limit=limit)
        if not items:
            return "No new memories waiting for review."
        lines = [f"New memories waiting for review ({len(items)}):"]
        for it in items:
            lines.append(f"#{it['id']} [{it['category']}] {it['key']}: {it['value']}")
        lines.append("Say 'keep <id>' to approve or 'forget <id>' to discard.")
        return "\n".join(lines)

    def keep_memory(self, candidate_id: int) -> Tuple[bool, str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, category, key, value, status FROM memory_candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if not row:
                return False, f"Memory #{candidate_id} not found."
            if contains_sensitive_memory_data(f"{row['key']} {row['value']}"):
                self._conn.execute(
                    "UPDATE memory_candidates SET status = 'rejected', reviewed_at = ? WHERE id = ?",
                    (_now_iso(), candidate_id),
                )
                self._conn.commit()
                return False, f"Memory #{candidate_id} contains sensitive data and was rejected."

            if row["status"] == "approved":
                return True, f"Memory #{candidate_id} is already approved."

            self._conn.execute(
                "UPDATE memory_candidates SET status = 'approved', reviewed_at = ? WHERE id = ?",
                (_now_iso(), candidate_id),
            )
            self._conn.execute(
                "DELETE FROM memories_fts WHERE candidate_id = ?",
                (candidate_id,),
            )
            self._conn.execute(
                "INSERT INTO memories_fts (candidate_id, category, key, value) VALUES (?, ?, ?, ?)",
                (row["id"], row["category"], row["key"], row["value"]),
            )
            self._conn.commit()
            return True, f"Saved memory #{candidate_id}: {row['key']} = {row['value']}."

    def forget_memory(self, candidate_id: int) -> Tuple[bool, str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, key, value FROM memory_candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if not row:
                return False, f"Memory #{candidate_id} not found."
            self._conn.execute(
                "UPDATE memory_candidates SET status = 'rejected', reviewed_at = ? WHERE id = ?",
                (_now_iso(), candidate_id),
            )
            self._conn.execute(
                "DELETE FROM memories_fts WHERE candidate_id = ?",
                (candidate_id,),
            )
            self._conn.commit()
            return True, f"Forgot memory #{candidate_id} ({row['key']})."

    def search_approved_memories(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Query ONLY approved facts via FTS5."""
        with self._lock:
            fts_q = _fts_query_terms(query)
            if fts_q:
                try:
                    rows = self._conn.execute(
                        """
                        SELECT m.candidate_id AS id, m.category, m.key, m.value
                        FROM memories_fts m
                        JOIN memory_candidates c ON c.id = m.candidate_id
                        WHERE c.status = 'approved' AND memories_fts MATCH ?
                        ORDER BY bm25(memories_fts)
                        LIMIT ?
                        """,
                        (fts_q, limit),
                    ).fetchall()
                    if rows:
                        return [dict(r) for r in rows]
                except Exception:
                    pass
            # Fall back to most recently approved facts if FTS didn't match specific tokens
            rows = self._conn.execute(
                """
                SELECT id, category, key, value
                FROM memory_candidates
                WHERE status = 'approved'
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_approved_context(self, query: str, limit: int = 5) -> str:
        items = self.search_approved_memories(query, limit=limit)
        if not items:
            return ""
        lines = ["APPROVED MEMORIES:"]
        for it in items:
            lines.append(f"- [{it['category']}] {it['key']}: {it['value']}")
        return "\n".join(lines)

    # ── Conversation Logging & Search (FTS5) ────────────────────────────

    def log_conversation(
        self,
        user_input: str,
        assistant_response: str,
        intent: str = "",
        created_at: Optional[str] = None,
    ) -> int:
        ts = created_at or _now_iso()
        day_key = ts[:10]
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO conversations (user_input, assistant_response, intent, created_at, day_key)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_input or "", assistant_response or "", intent or "", ts, day_key),
            )
            cid = int(cur.lastrowid)
            self._conn.execute(
                "INSERT INTO conversations_fts (conv_id, user_input, assistant_response, day_key) VALUES (?, ?, ?, ?)",
                (cid, user_input or "", assistant_response or "", day_key),
            )
            self._conn.commit()
            return cid

    def search_conversations(
        self,
        query: str = "",
        when: Optional[str] = None,
        limit: int = 5,
    ) -> str:
        """Search past conversations by date ('yesterday', 'today', YYYY-MM-DD) and/or FTS5 topic."""
        target_day: Optional[str] = None
        if when:
            wl = when.strip().lower()
            if wl == "yesterday":
                target_day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            elif wl == "today":
                target_day = _today_key()
            elif re.match(r"^\d{4}-\d{2}-\d{2}$", wl):
                target_day = wl

        fts_q = _fts_query_terms(query)
        rows: List[sqlite3.Row] = []

        with self._lock:
            if fts_q and target_day:
                try:
                    rows = self._conn.execute(
                        """
                        SELECT c.user_input, c.assistant_response, c.created_at
                        FROM conversations_fts f
                        JOIN conversations c ON c.id = f.conv_id
                        WHERE c.day_key = ? AND conversations_fts MATCH ?
                        ORDER BY c.id DESC
                        LIMIT ?
                        """,
                        (target_day, fts_q, limit),
                    ).fetchall()
                except Exception:
                    rows = []
            elif fts_q:
                try:
                    rows = self._conn.execute(
                        """
                        SELECT c.user_input, c.assistant_response, c.created_at
                        FROM conversations_fts f
                        JOIN conversations c ON c.id = f.conv_id
                        WHERE conversations_fts MATCH ?
                        ORDER BY bm25(conversations_fts)
                        LIMIT ?
                        """,
                        (fts_q, limit),
                    ).fetchall()
                except Exception:
                    rows = []
            elif target_day:
                rows = self._conn.execute(
                    """
                    SELECT user_input, assistant_response, created_at
                    FROM conversations
                    WHERE day_key = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (target_day, limit),
                ).fetchall()

        if not rows:
            scope = f" on {when}" if when else ""
            topic = f" about '{query}'" if query else ""
            return f"I didn't find any saved conversations{topic}{scope}."

        lines = []
        for r in rows:
            u = (r["user_input"] or "").strip()[:100]
            a = (r["assistant_response"] or "").strip()[:140]
            lines.append(f"[{r['created_at']}] You asked: \"{u}\" -> I replied: \"{a}\"")
        return "\n".join(lines)

    # ── Clipboard History (Text-Only, Max 500, Secret-Filtered) ─────────

    def record_clipboard_text(self, text: str) -> bool:
        """Record a clipboard snippet if non-empty, text-only, safe, and not duplicate."""
        if not isinstance(text, str):
            return False
        cleaned = text.strip()
        if not cleaned or len(cleaned) > 8000:
            return False
        if contains_sensitive_memory_data(cleaned):
            return False

        h = hashlib.sha256(cleaned.encode("utf-8", errors="ignore")).hexdigest()[:24]
        with self._lock:
            last = self._conn.execute(
                "SELECT content_hash FROM clipboard_history ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if last and last["content_hash"] == h:
                return False

            cur = self._conn.execute(
                "INSERT INTO clipboard_history (content, content_hash, created_at) VALUES (?, ?, ?)",
                (cleaned, h, _now_iso()),
            )
            clip_id = int(cur.lastrowid)
            self._conn.execute(
                "INSERT INTO clipboard_fts (clip_id, content) VALUES (?, ?)",
                (clip_id, cleaned),
            )
            # Enforce rolling cap of 500 items
            cnt_row = self._conn.execute("SELECT COUNT(*) AS n FROM clipboard_history").fetchone()
            if cnt_row and cnt_row["n"] > _MAX_CLIPBOARD_ITEMS:
                excess = cnt_row["n"] - _MAX_CLIPBOARD_ITEMS
                old_rows = self._conn.execute(
                    "SELECT id FROM clipboard_history ORDER BY id ASC LIMIT ?",
                    (excess,),
                ).fetchall()
                old_ids = [r["id"] for r in old_rows]
                if old_ids:
                    placeholders = ",".join("?" for _ in old_ids)
                    self._conn.execute(f"DELETE FROM clipboard_history WHERE id IN ({placeholders})", old_ids)
                    self._conn.execute(f"DELETE FROM clipboard_fts WHERE clip_id IN ({placeholders})", old_ids)
            self._conn.commit()
            return True

    def search_clipboard(self, query: str = "", limit: int = 5) -> str:
        fts_q = _fts_query_terms(query)
        rows: List[sqlite3.Row] = []
        with self._lock:
            if fts_q:
                try:
                    rows = self._conn.execute(
                        """
                        SELECT c.content, c.created_at
                        FROM clipboard_fts f
                        JOIN clipboard_history c ON c.id = f.clip_id
                        WHERE clipboard_fts MATCH ?
                        ORDER BY c.id DESC
                        LIMIT ?
                        """,
                        (fts_q, limit),
                    ).fetchall()
                except Exception:
                    rows = []
            else:
                rows = self._conn.execute(
                    "SELECT content, created_at FROM clipboard_history ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()

        if not rows:
            return f"Nothing found in clipboard history for '{query}'." if query else "Clipboard history is empty."
        lines = [f"[{r['created_at']}] {r['content'][:180]}" for r in rows]
        return "\n".join(lines)

    def start_clipboard_watcher(self, interval: float = 2.5) -> None:
        with self._lock:
            if self._watcher_thread and self._watcher_thread.is_alive():
                return
            self._watcher_stop.clear()

            def _loop():
                while not self._watcher_stop.wait(interval):
                    try:
                        clip = _read_system_clipboard()
                        if clip:
                            self.record_clipboard_text(clip)
                    except Exception:
                        pass

            self._watcher_thread = threading.Thread(
                target=_loop,
                name="BuddhaClipboardWatcher",
                daemon=True,
            )
            self._watcher_thread.start()

    def stop_clipboard_watcher(self) -> None:
        self._watcher_stop.set()

    # ── Personas ────────────────────────────────────────────────────────

    def list_personas(self) -> List[str]:
        if not self.personas_dir.exists():
            return ["default"]
        names = sorted(p.stem for p in self.personas_dir.glob("*.md"))
        return names or ["default"]

    def get_active_persona(self) -> str:
        with self._lock:
            row = self._conn.execute("SELECT v FROM meta WHERE k = 'active_persona'").fetchone()
            name = row["v"] if row else "cofounder"
        avail = self.list_personas()
        if name in avail:
            return name
        return "cofounder" if "cofounder" in avail else (avail[0] if avail else "default")

    def set_active_persona(self, name: str) -> Tuple[bool, str]:
        cleaned = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
        aliases = {
            "cofounder": "cofounder",
            "co_founder": "cofounder",
            "founder": "cofounder",
            "study": "study_buddy",
            "study_buddy": "study_buddy",
            "short": "short_answers",
            "concise": "short_answers",
            "brief": "short_answers",
            "short_answers": "short_answers",
            "formal": "formal",
            "executive": "formal",
            "default": "cofounder",
            "normal": "default",
        }
        target = aliases.get(cleaned, cleaned)
        avail = self.list_personas()
        if target not in avail:
            return False, f"Persona '{name}' not found. Available: {', '.join(avail)}."
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta (k, v) VALUES ('active_persona', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (target,),
            )
            self._conn.commit()
        return True, f"Switched persona to '{target.replace('_', ' ')}'."

    def get_active_persona_prompt(self) -> str:
        active = self.get_active_persona()
        pfile = self.personas_dir / f"{active}.md"
        if not pfile.exists():
            return ""
        try:
            return pfile.read_text(encoding="utf-8").strip()
        except Exception:
            return ""


_memory_store: Optional[FTSMemoryStore] = None
_store_lock = threading.Lock()


def get_memory_store() -> FTSMemoryStore:
    global _memory_store
    with _store_lock:
        if _memory_store is None:
            _memory_store = FTSMemoryStore()
        return _memory_store

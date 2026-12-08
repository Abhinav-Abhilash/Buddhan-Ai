"""
Checkpointed SQLite Background Task Runner & Selective Plan Mode Gate (Stage 5).

- Persists multi-step background tasks (e.g. deep research) step-by-step in
  DATA/buddha_safety.db (`bg_tasks`) so interrupted tasks resume after a crash/restart.
- Announces task completion via Voice (Fast_DF_TTS) and Telegram (telegram_bot).
- PlanGate triggers ONLY for multi-step tasks containing T2+ actions, research,
  or long multi-step commands — never for harmless combos like "open chrome and play music",
  and can be disabled anytime with "no plans" / BUDDHA_NO_PLANS=1.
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
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_ROOT_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = str(_ROOT_DIR / "DATA" / "buddha_safety.db")


class BackgroundTaskRunner:
    """Thread-safe checkpointed background task executor."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        announce_cb: Optional[Callable[[str], None]] = None,
    ):
        self.db_path = db_path or os.getenv("BUDDHA_SAFETY_DB", _DEFAULT_DB_PATH)
        self._announce_cb = announce_cb
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._cancel_flags: Dict[int, threading.Event] = {}
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bg_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    query TEXT NOT NULL,
                    step INTEGER NOT NULL DEFAULT 0,
                    total_steps INTEGER NOT NULL DEFAULT 4,
                    state_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'queued',  -- queued | running | done | cancelled | failed
                    result_path TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    error TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def _announce(self, msg: str) -> None:
        if self._announce_cb:
            try:
                self._announce_cb(msg)
                return
            except Exception:
                pass
        try:
            from TextToSpeech.Fast_DF_TTS import speak
            threading.Thread(target=speak, args=(msg,), daemon=True).start()
        except Exception:
            pass
        try:
            from telegram_bot import notify_telegram_users
            notify_telegram_users(msg)
        except Exception:
            pass

    def create_task(self, kind: str, query: str, total_steps: int = 4) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO bg_tasks (kind, query, step, total_steps, state_json, status, created_at, updated_at)
                VALUES (?, ?, 0, ?, '{}', 'queued', ?, ?)
                """,
                (kind, query.strip(), int(total_steps), now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def checkpoint(self, task_id: int, step: int, state: Dict[str, Any], status: str = "running") -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "UPDATE bg_tasks SET step = ?, state_json = ?, status = ?, updated_at = ? WHERE id = ?",
                (int(step), json.dumps(state, ensure_ascii=False, default=str), status, now, int(task_id)),
            )
            self._conn.commit()

    def is_cancelled(self, task_id: int) -> bool:
        with self._lock:
            evt = self._cancel_flags.get(int(task_id))
            if evt and evt.is_set():
                return True
            row = self._conn.execute("SELECT status FROM bg_tasks WHERE id = ?", (int(task_id),)).fetchone()
            return bool(row and row["status"] == "cancelled")

    def mark_done(self, task_id: int, summary: str, result_path: str = "", announce: bool = True) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "UPDATE bg_tasks SET status = 'done', summary = ?, result_path = ?, updated_at = ? WHERE id = ?",
                (summary, result_path, now, int(task_id)),
            )
            self._conn.commit()
        if announce:
            self._announce(f"Background task #{task_id} complete. {summary}")

    def mark_failed(self, task_id: int, error: str, announce: bool = True) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "UPDATE bg_tasks SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (str(error)[:500], now, int(task_id)),
            )
            self._conn.commit()
        if announce:
            self._announce(f"Background task #{task_id} failed: {str(error)[:120]}")

    def get_task(self, task_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM bg_tasks WHERE id = ?", (int(task_id),)).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["state"] = json.loads(d.get("state_json") or "{}")
            except Exception:
                d["state"] = {}
            return d

    def list_tasks(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM bg_tasks ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["state"] = json.loads(d.get("state_json") or "{}")
                except Exception:
                    d["state"] = {}
                out.append(d)
            return out

    def start_background(self, kind: str, query: str, runner_fn: Callable[[int, "BackgroundTaskRunner", Dict[str, Any]], Tuple[str, str]], total_steps: int = 4) -> int:
        tid = self.create_task(kind, query, total_steps=total_steps)
        self._spawn_worker(tid, runner_fn)
        return tid

    def _spawn_worker(self, task_id: int, runner_fn: Callable[[int, "BackgroundTaskRunner", Dict[str, Any]], Tuple[str, str]]) -> None:
        with self._lock:
            self._cancel_flags[task_id] = threading.Event()

        def _work():
            task = self.get_task(task_id)
            if not task or task["status"] == "cancelled":
                return
            try:
                self.checkpoint(task_id, task["step"], task["state"], status="running")
                summary, res_path = runner_fn(task_id, self, task["state"])
                if self.is_cancelled(task_id):
                    return
                self.mark_done(task_id, summary, result_path=res_path, announce=True)
            except Exception as exc:
                if not self.is_cancelled(task_id):
                    self.mark_failed(task_id, str(exc), announce=True)

        t = threading.Thread(target=_work, name=f"BuddhaBgTask-{task_id}", daemon=True)
        t.start()

    def resume_pending_tasks(self, runner_factory: Optional[Callable[[str, str], Callable]] = None) -> int:
        """Resume any tasks left in 'queued' or 'running' after a crash/restart."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bg_tasks WHERE status IN ('queued', 'running') ORDER BY id ASC"
            ).fetchall()
        resumed = 0
        for r in rows:
            tid = int(r["id"])
            kind = r["kind"]
            query = r["query"]
            if runner_factory:
                fn = runner_factory(kind, query)
            elif kind == "deep_research":
                from Brain.research import make_research_runner
                fn = make_research_runner(query)
            else:
                continue
            self._spawn_worker(tid, fn)
            resumed += 1
        return resumed

    def status_summary(self) -> str:
        tasks = self.list_tasks(limit=5)
        if not tasks:
            return "No background tasks recorded."
        lines = []
        for t in tasks:
            note = f" -> {t['result_path']}" if t.get("result_path") else ""
            lines.append(f"#{t['id']} [{t['status']}] ({t['step']}/{t['total_steps']}) {t['kind']}: {t['query'][:60]}{note}")
        return "Background tasks:\n" + "\n".join(lines)

    def cancel(self, task_id: Optional[int] = None) -> str:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            if task_id is None:
                row = self._conn.execute(
                    "SELECT id FROM bg_tasks WHERE status IN ('queued', 'running') ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if not row:
                    return "No active background task to cancel."
                task_id = int(row["id"])
            if task_id in self._cancel_flags:
                self._cancel_flags[task_id].set()
            cur = self._conn.execute(
                "UPDATE bg_tasks SET status = 'cancelled', updated_at = ? WHERE id = ? AND status IN ('queued', 'running')",
                (now, int(task_id)),
            )
            self._conn.commit()
            return f"Cancelled task #{task_id}." if cur.rowcount else f"Task #{task_id} is not active."

    def cancel_all(self) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            for evt in self._cancel_flags.values():
                evt.set()
            cur = self._conn.execute(
                "UPDATE bg_tasks SET status = 'cancelled', updated_at = ? WHERE status IN ('queued', 'running')",
                (now,),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


# ============================================================================
# SELECTIVE PLAN MODE GATE
# ============================================================================

class PlanGate:
    """
    Requires 'go ahead' ONLY for multi-step tasks with >= T2 actions,
    research requests, or long tasks — skips harmless T0/T1 combos and
    honors 'no plans' / BUDDHA_NO_PLANS=1.
    """

    PLAN_TTL_SECONDS = 90.0

    def __init__(self):
        self._lock = threading.RLock()
        self._no_plans: bool = (os.getenv("BUDDHA_NO_PLANS", "").strip().lower() in ("1", "true", "yes"))
        self._pending_plan_text: str = ""
        self._created_at: float = 0.0
        self._spoken_at: float = 0.0
        self._seq: int = 0
        self._window_seq: int = -1
        self._callback: Optional[Callable[[], Dict[str, Any]]] = None

    def set_no_plans(self, disabled: bool) -> None:
        with self._lock:
            self._no_plans = bool(disabled)

    def is_no_plans(self) -> bool:
        with self._lock:
            if os.getenv("BUDDHA_NO_PLANS", "").strip().lower() in ("1", "true", "yes"):
                return True
            return self._no_plans

    @staticmethod
    def _step_has_t2_or_higher(step_text: str) -> bool:
        from Brain.fast_path import try_fast_path
        from Brain.policy import RiskTier, get_tool_tier

        tl = (step_text or "").lower()
        # Try zero-LLM fast path tool check first
        fp = try_fast_path(step_text)
        if fp is not None:
            if fp["kind"] == "direct":
                return False  # T0
            if fp["kind"] == "action":
                tier, _ = get_tool_tier(fp["result"].tool, fp["result"].params)
                return tier >= RiskTier.T2

        t2_keywords = (
            "send ", "email ", "gmail ", "whatsapp", "delete ", "remove ",
            "write ", "create file", "shell ", "run command", "schedule ",
            "calendar", "drive", "post ", "tweet ", "webhook", "n8n", "research ",
        )
        return any(k in tl for k in t2_keywords)

    def should_require_plan(self, user_input: str, step_texts: List[str]) -> bool:
        if self.is_no_plans():
            return False
        tl = (user_input or "").lower()
        words = len(tl.split())
        if len(step_texts) <= 1:
            return ("research " in tl) or words >= 35
        if any(self._step_has_t2_or_higher(st) for st in step_texts):
            return True
        if len(step_texts) >= 4 or words >= 35 or "research " in tl:
            return True
        return False

    def propose(self, step_texts: List[str], on_confirm: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        numbered = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(step_texts))
        spoken = f"Here is my plan: {'; '.join(f'{i+1}) {s}' for i, s in enumerate(step_texts))}. Say 'go ahead' to execute, or 'cancel' to skip."
        with self._lock:
            self._pending_plan_text = spoken
            self._created_at = time.monotonic()
            self._spoken_at = 0.0
            self._seq += 1
            self._window_seq = -1
            self._callback = on_confirm
        return {
            "status": "plan_pending",
            "plan": numbered,
            "steps": list(step_texts),
            "response": spoken,
        }

    def is_active(self) -> bool:
        with self._lock:
            if not self._callback:
                return False
            if (time.monotonic() - self._created_at) > self.PLAN_TTL_SECONDS:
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
            q = self._pending_plan_text.lower()
        tl = (text or "").strip().lower()
        if not tl or not q:
            return False
        return SequenceMatcher(None, tl, q).ratio() >= 0.65

    def handle_answer(self, user_input: str) -> Dict[str, Any]:
        norm = re.sub(r"[^a-z0-9\s]", "", (user_input or "").lower()).strip()
        norm = re.sub(r"\s+", " ", norm)
        with self._lock:
            if not self.is_active():
                return {"status": "error", "response": "No active plan."}
            cb = self._callback
            self._clear_locked()

        if norm in ("go ahead", "yes go ahead", "proceed", "run it", "execute", "yes"):
            res = cb() if cb else {"status": "success", "response": "Plan executed."}
            return res if isinstance(res, dict) else {"status": "success", "response": str(res)}

        return {"status": "cancelled", "response": "Plan cancelled."}

    def reset(self) -> None:
        with self._lock:
            self._clear_locked()

    def _clear_locked(self) -> None:
        self._pending_plan_text = ""
        self._created_at = 0.0
        self._spoken_at = 0.0
        self._callback = None


_task_runner: Optional[BackgroundTaskRunner] = None
_plan_gate: Optional[PlanGate] = None
_bt_lock = threading.Lock()


def get_task_runner() -> BackgroundTaskRunner:
    global _task_runner
    with _bt_lock:
        if _task_runner is None:
            _task_runner = BackgroundTaskRunner()
        return _task_runner


def get_plan_gate() -> PlanGate:
    global _plan_gate
    with _bt_lock:
        if _plan_gate is None:
            _plan_gate = PlanGate()
        return _plan_gate

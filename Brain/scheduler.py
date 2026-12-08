"""
Lightweight SQLite Proactive Scheduler, Morning Briefing & Overnight Agent (Stage 4).

- Runs in a single background daemon thread (~15s poll interval, minimal RAM/CPU).
- Supports one-shot reminders ("remind me at 6 pm to ..."), interval schedules
  ("every 30 minutes ..."), and weekly/daily cron schedules ("every Monday at 9 ...").
- Builds & speaks the morning briefing ("brief me") from weather, Google Calendar,
  Gmail unread count/senders, SQLite reminders, and overnight Outbox drafts.
- Runs Overnight Agent at ~05:00 (or once at next startup if PC was off at 5am;
  strictly guarded in SQLite so it never runs twice in one calendar day).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_ROOT_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = str(_ROOT_DIR / "DATA" / "buddha_safety.db")

_WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}


def _parse_hhmm(time_str: str) -> Tuple[int, int]:
    s = (time_str or "").strip().lower()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", s)
    if not m:
        raise ValueError(f"Could not parse time '{time_str}'")
    hr = int(m.group(1))
    mn = int(m.group(2) or 0)
    ampm = m.group(3)
    if ampm == "pm" and hr < 12:
        hr += 12
    elif ampm == "am" and hr == 12:
        hr = 0
    if not (0 <= hr <= 23 and 0 <= mn <= 59):
        raise ValueError(f"Invalid time '{time_str}'")
    return hr, mn


class ProactiveScheduler:
    """Thread-safe SQLite scheduler for reminders, morning briefing, and overnight prep."""

    def __init__(self, db_path: Optional[str] = None, notify_cb: Optional[Callable[[str], None]] = None):
        self.db_path = db_path or os.getenv("BUDDHA_SAFETY_DB", _DEFAULT_DB_PATH)
        self._notify_cb = notify_cb
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS scheduler_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,            -- once | interval | cron
                    cron_expr TEXT DEFAULT '',     -- e.g. 'weekday=0;time=09:00' or 'daily;time=07:30'
                    interval_minutes INTEGER DEFAULT 0,
                    next_run_at TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS overnight_runs (
                    run_date TEXT PRIMARY KEY,
                    completed_at TEXT NOT NULL,
                    drafts_count INTEGER NOT NULL DEFAULT 0,
                    day_plan TEXT DEFAULT ''
                );
                """
            )
            self._conn.commit()

    def _deliver_notice(self, message: str) -> None:
        if self._notify_cb:
            try:
                self._notify_cb(message)
                return
            except Exception:
                pass
        try:
            from notification import Alert
            Alert(message)
        except Exception:
            pass
        try:
            from TextToSpeech.Fast_DF_TTS import speak
            threading.Thread(target=speak, args=(message,), daemon=True).start()
        except Exception:
            print(f"[Scheduler] {message}")

    def add_once(self, title: str, run_at: datetime) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO scheduler_jobs (title, kind, next_run_at, created_at) VALUES (?, 'once', ?, ?)",
                (title.strip(), run_at.isoformat(timespec="seconds"), now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def add_interval(self, title: str, minutes: int, start_from: Optional[datetime] = None) -> int:
        mins = max(1, int(minutes))
        base = start_from or datetime.now()
        nxt = base + timedelta(minutes=mins)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO scheduler_jobs (title, kind, interval_minutes, next_run_at, created_at) VALUES (?, 'interval', ?, ?, ?)",
                (title.strip(), mins, nxt.isoformat(timespec="seconds"), base.isoformat(timespec="seconds")),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def add_cron(self, title: str, hhmm: str, weekday: Optional[int] = None, now: Optional[datetime] = None) -> int:
        hr, mn = _parse_hhmm(hhmm)
        ref = now or datetime.now()
        cand = ref.replace(hour=hr, minute=mn, second=0, microsecond=0)
        if weekday is not None:
            days_ahead = (int(weekday) - ref.weekday()) % 7
            cand = cand + timedelta(days=days_ahead)
            if cand <= ref:
                cand += timedelta(days=7)
            expr = f"weekday={int(weekday)};time={hr:02d}:{mn:02d}"
        else:
            if cand <= ref:
                cand += timedelta(days=1)
            expr = f"daily;time={hr:02d}:{mn:02d}"

        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO scheduler_jobs (title, kind, cron_expr, next_run_at, created_at) VALUES (?, 'cron', ?, ?, ?)",
                (title.strip(), expr, cand.isoformat(timespec="seconds"), ref.isoformat(timespec="seconds")),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_jobs(self, include_disabled: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            if include_disabled:
                rows = self._conn.execute("SELECT * FROM scheduler_jobs ORDER BY id ASC").fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM scheduler_jobs WHERE enabled = 1 ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def cancel_job(self, job_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("UPDATE scheduler_jobs SET enabled = 0 WHERE id = ?", (int(job_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def parse_and_schedule(self, text: str, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Parse natural reminder/cron sentences and persist to SQLite."""
        ref = now or datetime.now()
        raw = (text or "").strip()
        tl = raw.lower()

        # 1) "remind me in N minutes/hours to <task>"
        m_in = re.search(r"\bin\s+(\d+)\s*(minutes?|mins?|m|hours?|hrs?|h)\s+(?:to\s+)?(.+)$", tl)
        if m_in:
            n = int(m_in.group(1))
            u = m_in.group(2)[0]
            task = raw[m_in.start(3):].strip(" .")
            run_at = ref + (timedelta(hours=n) if u == "h" else timedelta(minutes=n))
            jid = self.add_once(task, run_at)
            return {"status": "success", "id": jid, "response": f"Reminder #{jid} set for {run_at.strftime('%I:%M %p').lstrip('0')}: {task}"}

        # 2) "remind me at 6 pm to <task>"
        m_at = re.search(r"\bat\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s+(?:to\s+)?(.+)$", tl)
        if m_at and "every " not in tl:
            hr, mn = _parse_hhmm(m_at.group(1))
            task = raw[m_at.start(2):].strip(" .")
            run_at = ref.replace(hour=hr, minute=mn, second=0, microsecond=0)
            if run_at <= ref:
                run_at += timedelta(days=1)
            jid = self.add_once(task, run_at)
            return {"status": "success", "id": jid, "response": f"Reminder #{jid} set for {run_at.strftime('%Y-%m-%d %I:%M %p')}: {task}"}

        # 3) "every N minutes <task>"
        m_ev_min = re.search(r"\bevery\s+(\d+)\s*(?:minutes?|mins?)\s+(?:to\s+)?(.+)$", tl)
        if m_ev_min:
            mins = int(m_ev_min.group(1))
            task = raw[m_ev_min.start(2):].strip(" .")
            jid = self.add_interval(task, mins, start_from=ref)
            return {"status": "success", "id": jid, "response": f"Scheduled recurring reminder #{jid} every {mins} minutes: {task}"}

        # 4) "every Monday at 9 [am/pm] [to] <task>" or "every day at 9 am <task>"
        m_cron = re.search(
            r"\bevery\s+(monday|mon|tuesday|tue|tues|wednesday|wed|thursday|thu|thur|thurs|friday|fri|saturday|sat|sunday|sun|day)\s+"
            r"(?:at\s+)?(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s*(?:to\s+)?(.+)$",
            tl,
        )
        if m_cron:
            day_tok = m_cron.group(1)
            weekday = None if day_tok == "day" else _WEEKDAYS[day_tok]
            time_tok = m_cron.group(2)
            task = raw[m_cron.start(3):].strip(" .")
            jid = self.add_cron(task, time_tok, weekday=weekday, now=ref)
            return {"status": "success", "id": jid, "response": f"Scheduled recurring job #{jid} ({day_tok} at {time_tok}): {task}"}

        return {"status": "error", "response": f"Could not parse schedule from '{raw}'."}

    def _advance_cron(self, expr: str, prev_run: datetime) -> datetime:
        parts = dict(kv.split("=", 1) for kv in expr.split(";") if "=" in kv)
        hr, mn = _parse_hhmm(parts.get("time", "09:00"))
        if "weekday" in parts:
            return (prev_run + timedelta(days=7)).replace(hour=hr, minute=mn, second=0, microsecond=0)
        return (prev_run + timedelta(days=1)).replace(hour=hr, minute=mn, second=0, microsecond=0)

    def run_due_jobs(self, now: Optional[datetime] = None) -> List[str]:
        ref = now or datetime.now()
        fired: List[str] = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM scheduler_jobs WHERE enabled = 1 AND next_run_at <= ? ORDER BY next_run_at ASC",
                (ref.isoformat(timespec="seconds"),),
            ).fetchall()

        for row in rows:
            jid = int(row["id"])
            title = row["title"]
            kind = row["kind"]

            if title == "__MORNING_BRIEFING__":
                brief = self.build_morning_briefing(ref)
                self._deliver_notice(brief)
            elif title == "__OVERNIGHT_AGENT__":
                self.run_overnight_agent(ref)
            else:
                self._deliver_notice(f"Reminder: {title}")
            fired.append(title)

            with self._lock:
                if kind == "once":
                    self._conn.execute(
                        "UPDATE scheduler_jobs SET enabled = 0, last_run_at = ? WHERE id = ?",
                        (ref.isoformat(timespec="seconds"), jid),
                    )
                elif kind == "interval":
                    nxt = ref + timedelta(minutes=max(1, int(row["interval_minutes"] or 60)))
                    self._conn.execute(
                        "UPDATE scheduler_jobs SET last_run_at = ?, next_run_at = ? WHERE id = ?",
                        (ref.isoformat(timespec="seconds"), nxt.isoformat(timespec="seconds"), jid),
                    )
                elif kind == "cron":
                    nxt = self._advance_cron(row["cron_expr"], ref)
                    self._conn.execute(
                        "UPDATE scheduler_jobs SET last_run_at = ?, next_run_at = ? WHERE id = ?",
                        (ref.isoformat(timespec="seconds"), nxt.isoformat(timespec="seconds"), jid),
                    )
                self._conn.commit()
        return fired

    def has_overnight_run_today(self, now: Optional[datetime] = None) -> bool:
        today = (now or datetime.now()).strftime("%Y-%m-%d")
        with self._lock:
            row = self._conn.execute("SELECT run_date FROM overnight_runs WHERE run_date = ?", (today,)).fetchone()
            return row is not None

    def get_today_overnight_plan(self, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        today = (now or datetime.now()).strftime("%Y-%m-%d")
        with self._lock:
            row = self._conn.execute("SELECT * FROM overnight_runs WHERE run_date = ?", (today,)).fetchone()
            return dict(row) if row else None

    def run_overnight_agent(
        self,
        now: Optional[datetime] = None,
        force_catchup: bool = False,
    ) -> Dict[str, Any]:
        """
        Prepare draft replies to important unread emails and a day plan,
        placing drafts into ApprovalOutbox as pending (never sending anything).
        Runs once per day at ~05:00 OR at next startup if PC was off at 5am.
        """
        ref = now or datetime.now()
        today = ref.strftime("%Y-%m-%d")
        ov_time = (os.getenv("BUDDHA_OVERNIGHT_TIME") or "05:00").strip()
        ov_hr, ov_mn = _parse_hhmm(ov_time)
        scheduled_dt = ref.replace(hour=ov_hr, minute=ov_mn, second=0, microsecond=0)

        with self._lock:
            if self.has_overnight_run_today(ref):
                return {"status": "skipped", "reason": "already_ran_today", "date": today}
            if not force_catchup and ref < scheduled_dt:
                return {"status": "skipped", "reason": "before_0500", "date": today}
            # Claim today atomically first so it can NEVER run twice in one day
            self._conn.execute(
                "INSERT INTO overnight_runs (run_date, completed_at, drafts_count, day_plan) VALUES (?, ?, 0, '')",
                (today, ref.isoformat(timespec="seconds")),
            )
            self._conn.commit()

        drafts_queued = 0
        unread_emails: List[Dict[str, Any]] = []
        cal_events: List[Dict[str, Any]] = []

        try:
            from Brain.google_workspace_client import get_google_client
            client = get_google_client()
            ures = client.gmail_list_unread(5)
            if ures.get("status") == "success":
                udata = ures.get("data")
                unread_emails = udata if isinstance(udata, list) else (udata or {}).get("emails", [])
            cres = client.calendar_get_today()
            if cres.get("status") == "success":
                cdata = cres.get("data")
                cal_events = cdata if isinstance(cdata, list) else (cdata or {}).get("events", [])
        except Exception:
            pass

        # Draft replies for up to 2 unread emails into Outbox (never send!)
        try:
            from Brain.outbox import get_outbox
            from Brain.router import get_model_router

            ob = get_outbox()
            mr = get_model_router()
            for em in unread_emails[:2]:
                sender = str(em.get("from", "Sender"))
                subj = str(em.get("subject", "(No subject)"))
                snip = str(em.get("snippet", ""))[:200]
                prompt = (
                    f"Write a short polite draft reply (3-4 sentences) for this unread email.\n"
                    f"From: {sender}\nSubject: {subj}\nSnippet: {snip}"
                )
                r = mr.chat([{"role": "user", "content": prompt}], task_type="email_compose", max_tokens=220)
                body = r.content or f"Hi,\n\nThank you for your email regarding '{subj}'. I will review this shortly and get back to you.\n\nBest regards,\nAbhinav"
                ob.upsert_email_draft(
                    draft_ref=f"overnight:{today}:{subj[:30]}",
                    to_email=sender,
                    subject=f"Re: {subj}" if not subj.lower().startswith("re:") else subj,
                    body=body,
                )
                drafts_queued += 1
        except Exception as exc:
            print(f"[OvernightAgent] Draft prep note: {exc}")

        reminders = [j for j in self.list_jobs() if not j["title"].startswith("__")]
        plan_parts = [
            f"Day plan for {today}:",
            f"- Calendar events: {len(cal_events)}",
            f"- Active reminders: {len(reminders)}",
            f"- Unread emails reviewed: {len(unread_emails)} ({drafts_queued} pending draft(s) placed in Outbox)",
        ]
        day_plan = "\n".join(plan_parts)

        with self._lock:
            self._conn.execute(
                "UPDATE overnight_runs SET completed_at = ?, drafts_count = ?, day_plan = ? WHERE run_date = ?",
                (datetime.now().isoformat(timespec="seconds"), drafts_queued, day_plan, today),
            )
            self._conn.commit()

        return {"status": "success", "date": today, "drafts_count": drafts_queued, "day_plan": day_plan}

    def build_morning_briefing(self, now: Optional[datetime] = None) -> str:
        """Assemble spoken morning briefing: weather, calendar, unread emails, reminders, overnight drafts."""
        ref = now or datetime.now()
        parts: List[str] = [f"Good morning! Here is your briefing for {ref.strftime('%A, %B %d')}."]

        # 1. Weather
        try:
            from Tools.weather import get_weather_by_address
            from buddha_config import DEFAULT_LOCATION
            w = get_weather_by_address(DEFAULT_LOCATION)
            if w:
                parts.append(f"Weather: {str(w).splitlines()[0]}.")
        except Exception:
            parts.append("Weather information is unavailable right now.")

        # 2. Calendar
        try:
            from Brain.google_workspace_client import get_google_client
            client = get_google_client()
            cres = client.calendar_get_today()
            if cres.get("status") == "success":
                cdata = cres.get("data")
                events = cdata if isinstance(cdata, list) else (cdata or {}).get("events", [])
                if not events:
                    parts.append("Calendar: you have no events scheduled today.")
                else:
                    titles = ", ".join(str(e.get("title", "Untitled")) for e in events[:3])
                    parts.append(f"Calendar: {len(events)} event(s) today including {titles}.")

            # 3. Unread email count & top senders
            ures = client.gmail_list_unread(5)
            if ures.get("status") == "success":
                udata = ures.get("data")
                emails = udata if isinstance(udata, list) else (udata or {}).get("emails", [])
                if not emails:
                    parts.append("Email: zero unread messages.")
                else:
                    senders = [str(e.get("from", "Unknown")).split("<")[0].strip() for e in emails[:3]]
                    parts.append(f"Email: {len(emails)} unread message(s), top senders: {', '.join(senders)}.")
        except Exception:
            pass

        # 4. Reminders
        rems = [j for j in self.list_jobs() if not j["title"].startswith("__")]
        if rems:
            top = ", ".join(r["title"] for r in rems[:3])
            parts.append(f"Reminders: {len(rems)} active ({top}).")
        else:
            parts.append("Reminders: none active.")

        # 5. Overnight Outbox items
        try:
            from Brain.outbox import get_outbox
            pending = get_outbox().list_items(status="pending")
            ov = self.get_today_overnight_plan(ref)
            if pending or (ov and ov.get("drafts_count", 0) > 0):
                parts.append(f"Overnight prep: you have {len(pending)} pending item(s) waiting in your Approval Outbox.")
        except Exception:
            pass

        return " ".join(parts)

    def _ensure_builtin_daily_jobs(self) -> None:
        brief_time = (os.getenv("BUDDHA_BRIEFING_TIME") or "07:30").strip()
        with self._lock:
            existing = {r["title"] for r in self.list_jobs()}
        if "__MORNING_BRIEFING__" not in existing:
            try:
                self.add_cron("__MORNING_BRIEFING__", brief_time)
            except Exception:
                pass
        if "__OVERNIGHT_AGENT__" not in existing:
            ov_time = (os.getenv("BUDDHA_OVERNIGHT_TIME") or "05:00").strip()
            try:
                self.add_cron("__OVERNIGHT_AGENT__", ov_time)
            except Exception:
                pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._ensure_builtin_daily_jobs()
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="BuddhaScheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()

    def _loop(self) -> None:
        # On startup: if PC was off at 5am and today hasn't run yet, run overnight agent once
        try:
            self.run_overnight_agent()
        except Exception:
            pass

        while not self._stop_evt.wait(15.0):
            try:
                self.run_due_jobs()
            except Exception:
                pass

    def close(self) -> None:
        self.stop()
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


_scheduler_instance: Optional[ProactiveScheduler] = None
_sched_lock = threading.Lock()


def get_scheduler() -> ProactiveScheduler:
    global _scheduler_instance
    with _sched_lock:
        if _scheduler_instance is None:
            _scheduler_instance = ProactiveScheduler()
        return _scheduler_instance


def start_scheduler() -> ProactiveScheduler:
    sched = get_scheduler()
    sched.start()
    return sched

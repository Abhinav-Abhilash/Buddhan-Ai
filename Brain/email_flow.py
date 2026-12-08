"""
Conversational Email-Drafting State Machine for BUDDHA.

Additive flow:
- Triggered deterministically BEFORE slow local LLM / task decomposition steps
  only on compose phrases (write / draft / compose / create + email / mail).
- Guided scripted questions (zero LLM calls per question).
- Looks up contacts in DATA/contacts.json (optional "email" field); if missing,
  opens a non-blocking 60s typed-input PyQt6 dialog (or accepts typed text).
- Uses ONE cloud LLM call (Brain/cloud_llm.py) to compose the body, signed from
  buddha_config.USER_PROFILE, without inventing any facts.
- Creates/updates/deletes/sends a real Gmail Draft via GoogleWorkspaceClient
  (draftId tracked cleanly so edits update the same draft and sending calls
  send_draft(draftId) without duplicating).
- Drafts only by default; requires exact confirmation phrase "yes, send it".
- Auto-expires after 3 minutes of inactivity; supports cancel at any step.
- Never logs full email bodies.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from difflib import SequenceMatcher
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Brain.cloud_llm import CloudLLMError, generate_text as cloud_generate_text
from Brain.google_workspace_client import get_google_client
from buddha_config import ADDRESS_AS, ASSISTANT_NAME, USER_PROFILE

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONTACTS_PATH = os.path.join(_ROOT_DIR, "DATA", "contacts.json")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_EMAIL_EXTRACT_RE = re.compile(r"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})")

FLOW_EXPIRY_SECONDS = 180.0
TYPED_PROMPT_TIMEOUT_SECONDS = 60

# Deterministic compose-only trigger:
# Must contain compose verb + email/mail noun; excludes read/check/search/send commands.
_TRIGGER_RE = re.compile(
    r"\b(write|draft|compose|create)\b(?:\s+\w+){0,4}\s+\b(an?\s+)?(e-?mail|mail)\b",
    re.IGNORECASE,
)
_EXCLUDED_NON_COMPOSE_RE = re.compile(
    r"^\s*(?:check|summarize|summarise|read|find|search|list|show|get|open|send)\b",
    re.IGNORECASE,
)

_CANCEL_PHRASES = {
    "cancel",
    "cancel email",
    "cancel draft",
    "stop",
    "never mind",
    "nevermind",
    "abort",
    "forget it",
    "quit",
    "exit",
}

_NO_WORDS = {"no", "nope", "none", "nah", "skip", "nothing", "no thanks", "not needed"}
_YES_WORDS = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "confirm", "looks good", "fine", "good"}


class EmailFlowStep(Enum):
    IDLE = "idle"
    AWAITING_TO = "awaiting_to"
    AWAITING_TO_TYPED = "awaiting_to_typed"
    AWAITING_TOPIC = "awaiting_topic"
    AWAITING_DETAILS = "awaiting_details"
    AWAITING_TONE = "awaiting_tone"
    AWAITING_CC_ASK = "awaiting_cc_ask"
    AWAITING_CC_WHO = "awaiting_cc_who"
    AWAITING_CC_TYPED = "awaiting_cc_typed"
    AWAITING_BCC_WHO = "awaiting_bcc_who"
    AWAITING_BCC_TYPED = "awaiting_bcc_typed"
    AWAITING_SUBJECT_CONFIRM = "awaiting_subject_confirm"
    AWAITING_MISSING_INFO = "awaiting_missing_info"
    REVIEWING = "reviewing"
    AWAITING_EDIT = "awaiting_edit"
    CONFIRMING_SEND = "confirming_send"


class EmailDraftFlow:
    """Thread-safe guided state machine for composing & managing Gmail drafts."""

    def __init__(self):
        self._lock = threading.RLock()
        self._step = EmailFlowStep.IDLE
        self._last_activity = 0.0
        self._last_question = ""
        self._question_spoken_at = 0.0
        self._question_seq = 0
        self._window_opened_for_seq = -1
        self._pending_typed_field: Optional[str] = None
        self._dialog_seq = 0
        self._interactive_dialogs = True
        self._reset_fields()

    def _reset_fields(self):
        self._to_name: str = ""
        self._to_email: str = ""
        self._cc_emails: List[str] = []
        self._bcc_emails: List[str] = []
        self._topic: str = ""
        self._details: str = ""
        self._tone: str = "formal"
        self._subject: str = ""
        self._body: str = ""
        self._draft_id: str = ""
        self._pending_recipient_hint: str = ""
        self._missing_question: str = ""

    # ------------------------------------------------------------------
    # Public state inspection helpers (used by STT, SpeechBuffer, Routers)
    # ------------------------------------------------------------------

    @staticmethod
    def matches_trigger(text: str) -> bool:
        """
        Return True ONLY on explicit compose phrases (write/draft/compose/create + email/mail).
        Preserves existing "check my email", "summarize my inbox", "find emails", "send email to X".
        """
        if not text or not text.strip():
            return False
        t = text.strip()
        if _EXCLUDED_NON_COMPOSE_RE.match(t) and not _TRIGGER_RE.search(t):
            return False
        if re.match(r"^\s*(?:check|summarize|summarise|find|search|send)\s+(?:my\s+|an?\s+)?(?:e-?mail|emails|inbox|mail)\b", t, re.I):
            return False
        return bool(_TRIGGER_RE.search(t))

    def is_active(self) -> bool:
        """Return True when a flow is active and not expired (auto-expires after 3 min)."""
        with self._lock:
            if self._step == EmailFlowStep.IDLE:
                return False
            if (time.monotonic() - self._last_activity) > FLOW_EXPIRY_SECONDS:
                self._clear_locked()
                return False
            return True

    @property
    def step(self) -> EmailFlowStep:
        with self._lock:
            self.is_active()
            return self._step

    @property
    def last_question(self) -> str:
        with self._lock:
            return self._last_question

    def is_awaiting_typed_address(self) -> bool:
        with self._lock:
            return self._step in (
                EmailFlowStep.AWAITING_TO_TYPED,
                EmailFlowStep.AWAITING_CC_TYPED,
                EmailFlowStep.AWAITING_BCC_TYPED,
            )

    def is_echo_of_question(self, text: str) -> bool:
        """Detect if recognized speech is an acoustic echo of the last question asked."""
        if not text:
            return False
        with self._lock:
            q = self._last_question
        if not q:
            return False
        a = re.sub(r"[^a-z0-9\s]", "", text.lower()).strip()
        b = re.sub(r"[^a-z0-9\s]", "", q.lower()).strip()
        if not a or not b:
            return False
        if a == b or (len(a) >= 12 and a in b):
            return True
        ratio = SequenceMatcher(None, a, b).ratio()
        if ratio >= 0.68:
            return True
        a_words = set(a.split())
        b_words = set(b.split())
        if len(a_words) >= 4 and len(a_words & b_words) / len(a_words) >= 0.80:
            return True
        return False

    def set_interactive_dialogs(self, enabled: bool):
        """Enable/disable PyQt6 popup prompt (disabled automatically in CLI/typed test mode)."""
        with self._lock:
            self._interactive_dialogs = bool(enabled)

    def reset(self):
        with self._lock:
            self._clear_locked()

    def _clear_locked(self):
        self._step = EmailFlowStep.IDLE
        self._last_activity = 0.0
        self._last_question = ""
        self._question_spoken_at = 0.0
        self._question_seq = 0
        self._window_opened_for_seq = -1
        self._pending_typed_field = None
        self._dialog_seq += 1
        self._reset_fields()

    def ensure_post_tts_window(self, window_seconds: float = 20.0) -> Optional[float]:
        """
        Start (after TTS ends) or return remaining seconds in the 20s no-wake-word window
        for the current question. Returns None once the 20s window has elapsed.
        """
        with self._lock:
            if not self.is_active():
                return None
            if self._window_opened_for_seq != self._question_seq:
                self._window_opened_for_seq = self._question_seq
                self._question_spoken_at = time.monotonic()
            remaining = window_seconds - (time.monotonic() - self._question_spoken_at)
            return remaining if remaining > 0.2 else None

    # ------------------------------------------------------------------
    # Contacts & Email Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def is_valid_email(addr: str) -> bool:
        return bool(addr and _EMAIL_RE.match(addr.strip()))

    @staticmethod
    def _load_contacts() -> List[Dict[str, Any]]:
        if not os.path.isfile(_CONTACTS_PATH):
            return []
        try:
            with open(_CONTACTS_PATH, "r", encoding="utf-8") as f:
                return json.load(f).get("contacts", [])
        except Exception:
            return []

    @classmethod
    def lookup_contact_email(cls, query: str) -> Tuple[str, str, Optional[str]]:
        """
        Look up recipient in DATA/contacts.json.
        Returns (resolved_name, resolved_email, status) where status is:
        - "found_email": matched contact with non-empty valid email (or spoken literal email)
        - "missing_email": matched contact, but "email" field is absent/empty
        - "not_found": no contact matched
        """
        q = (query or "").strip()
        m = _EMAIL_EXTRACT_RE.search(q)
        if m:
            addr = m.group(1).strip()
            return (addr.split("@")[0], addr, "found_email")

        ql = q.lower().strip()
        contacts = cls._load_contacts()

        best_contact = None
        best_score = 0.0
        for c in contacts:
            name = (c.get("name") or "").strip()
            aliases = [str(a).strip() for a in (c.get("aliases") or [])]
            candidates = [name] + aliases
            for cand in candidates:
                cl = cand.lower()
                if not cl:
                    continue
                if cl == ql:
                    best_contact = c
                    best_score = 1.0
                    break
                if ql in cl or cl in ql:
                    score = 0.85
                else:
                    score = SequenceMatcher(None, ql, cl).ratio()
                if score > best_score and score >= 0.72:
                    best_score = score
                    best_contact = c
            if best_score == 1.0:
                break

        if best_contact:
            cname = best_contact.get("name", q)
            email = (best_contact.get("email") or "").strip()
            if cls.is_valid_email(email):
                return (cname, email, "found_email")
            return (cname, "", "missing_email")

        return (q, "", "not_found")

    @staticmethod
    def _propose_subject(topic: str) -> str:
        t = re.sub(r"^(about|regarding|re:?|on|for)\s+", "", (topic or "").strip(), flags=re.I)
        t = re.sub(r"[.!?]+$", "", t).strip()
        if not t:
            return "Quick Note"
        words = t.split()
        if len(words) > 9:
            t = " ".join(words[:9])
        return t[0].upper() + t[1:]

    @staticmethod
    def _is_cancel(text: str) -> bool:
        tl = re.sub(r"[^a-z\s]", "", (text or "").lower()).strip()
        if tl in _CANCEL_PHRASES:
            return True
        if tl.startswith(("buddha stop", "hey buddha stop", "cancel ", "never mind")):
            return True
        return False

    def _spawn_typed_email_dialog(self, field_kind: str, prompt_text: str):
        """Launch non-blocking 60s PyQt6 email input dialog on a daemon thread."""
        with self._lock:
            if not self._interactive_dialogs:
                return
            self._dialog_seq += 1
            my_seq = self._dialog_seq

        def _worker():
            try:
                from UI.email_input_dialog import prompt_email_dialog
                typed = prompt_email_dialog(
                    prompt_text=prompt_text,
                    title=f"{ASSISTANT_NAME} — Type Email Address ({field_kind.upper()})",
                    timeout_seconds=TYPED_PROMPT_TIMEOUT_SECONDS,
                )
            except Exception:
                typed = None

            if not typed:
                return

            with self._lock:
                if my_seq != self._dialog_seq or not self.is_awaiting_typed_address():
                    return

            # Submit typed address back into flow and speak next scripted prompt cleanly
            res = self.handle_turn(typed)
            reply = res.get("response", "")
            if reply:
                try:
                    from shared_state import ui_buddha_message
                    from TextToSpeech.Fast_DF_TTS import speak
                    ui_buddha_message(reply)
                    threading.Thread(target=speak, args=(reply,), daemon=True).start()
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True, name="EmailTypedDialog").start()

    # ------------------------------------------------------------------
    # LLM Email Composition (1 cloud call, grounded strictly in user answers)
    # ------------------------------------------------------------------

    def _compose_body_with_cloud_llm(self, edit_instruction: str = "") -> Tuple[Optional[str], Optional[str]]:
        """
        Compose or revise email body using ONE cloud LLM call.
        Returns (body_text, missing_question_or_error).
        """
        sig_name = USER_PROFILE.get("full_name") or USER_PROFILE.get("name") or ADDRESS_AS
        system_prompt = (
            "You write concise, natural emails strictly from facts provided by the user. "
            "ABSOLUTE RULES:\n"
            "1. NEVER invent dates, times, prices, metrics, people, or filenames the user did not supply.\n"
            "2. Because this creates a text-only draft (binary files are attached manually later), if the user asks to "
            "mention an attachment (e.g., 'attach the report'), simply reference it naturally in the email text.\n"
            "3. Only if the user asks to include a specific text fact they omitted (e.g., an unstated date or amount), "
            "reply ONLY with: MISSING: <one short question asking for that exact info>.\n"
            "4. Otherwise reply ONLY with the ready-to-send email body text (no Subject line, no JSON, no markdown code fences).\n"
            f"5. Sign off naturally using the sender name: {sig_name}. "
            "Use a greeting appropriate for the individual recipient (or 'Hello,' if their display name is an email handle) — never say 'Dear Team' for a single person unless requested."
        )

        if edit_instruction and self._body:
            user_prompt = (
                f"Recipient: {self._to_name} <{self._to_email}>\n"
                f"Subject: {self._subject}\n"
                f"Tone: {self._tone}\n"
                f"Original details: {self._details or 'None'}\n\n"
                f"Current email body:\n{self._body}\n\n"
                f"Requested change: {edit_instruction}\n\n"
                "Rewrite the email body applying ONLY the requested change."
            )
        else:
            user_prompt = (
                f"Sender name: {sig_name}\n"
                f"Recipient: {self._to_name} <{self._to_email}>\n"
                f"Subject: {self._subject}\n"
                f"Tone: {self._tone}\n"
                f"What it is about: {self._topic}\n"
                f"Specific details provided by user: {self._details or 'None'}\n"
                "\nWrite the email body now."
            )

        try:
            out = cloud_generate_text(
                prompt=user_prompt,
                system_instruction=system_prompt,
                temperature=0.35,
                max_output_tokens=700,
                timeout=20,
            ).strip()
        except CloudLLMError as exc:
            return None, f"ERROR:{exc}"

        if out.upper().startswith("MISSING:"):
            q = out.split(":", 1)[1].strip()
            return None, f"MISSING:{q}"

        # Strip accidental Subject: header if model added one
        lines = out.splitlines()
        if lines and lines[0].lower().startswith("subject:"):
            out = "\n".join(lines[1:]).lstrip()
        return out, None

    def _save_or_update_gmail_draft(self) -> Tuple[bool, str]:
        """Create or update Gmail draft via GoogleWorkspaceClient. Never logs email body."""
        client = get_google_client()
        cc_str = ", ".join(self._cc_emails)
        bcc_str = ", ".join(self._bcc_emails)

        if self._draft_id:
            res = client.update_draft(
                draft_id=self._draft_id,
                to=self._to_email,
                subject=self._subject,
                body=self._body,
                cc=cc_str,
                bcc=bcc_str,
            )
        else:
            res = client.create_draft(
                to=self._to_email,
                subject=self._subject,
                body=self._body,
                cc=cc_str,
                bcc=bcc_str,
            )

        if res.get("status") != "success":
            err = res.get("error", "Apps Script draft request failed")
            print(f"[EmailFlow] Gmail draft error: {err}")
            try:
                from Brain.outbox import get_outbox
                get_outbox().upsert_email_draft(
                    draft_ref=self._draft_id,
                    to_email=self._to_email,
                    subject=self._subject,
                    body=self._body,
                    cc=cc_str,
                    bcc=bcc_str,
                )
            except Exception:
                pass
            return False, str(err)

        data = res.get("data") or {}
        if data.get("draftId"):
            self._draft_id = str(data["draftId"])
        print(f"[EmailFlow] Draft synced draftId={self._draft_id} to={self._to_email} subject={self._subject!r}")
        try:
            from Brain.outbox import get_outbox
            get_outbox().upsert_email_draft(
                draft_ref=self._draft_id,
                to_email=self._to_email,
                subject=self._subject,
                body=self._body,
                cc=cc_str,
                bcc=bcc_str,
            )
        except Exception:
            pass
        return True, self._draft_id

    def _format_summary_and_options(self, draft_saved: bool, draft_err: str = "") -> str:
        first_line = next((ln.strip() for ln in (self._body or "").splitlines() if ln.strip()), "")
        gist = (first_line[:95] + "...") if len(first_line) > 95 else first_line
        cc_part = f", CC {', '.join(self._cc_emails)}" if self._cc_emails else ""
        if draft_saved:
            prefix = f"Draft saved in Gmail to {self._to_name or self._to_email}{cc_part}, subject {self._subject}."
        else:
            prefix = (
                f"Composed email to {self._to_name or self._to_email}{cc_part}, subject {self._subject}, "
                f"but could not save to Gmail ({draft_err})."
            )
        return (
            f"{prefix} Gist: {gist} "
            "You can say read it out, change tone, edit, send, or discard."
        )

    # ------------------------------------------------------------------
    # State Machine Turn Handler
    # ------------------------------------------------------------------

    def _reply(self, text: str, status: str = "success", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            self._last_question = text
            self._question_seq += 1
            self._last_activity = time.monotonic()
            current_step = self._step.value
        payload: Dict[str, Any] = {
            "status": status,
            "intent": "EMAIL_FLOW",
            "step": current_step,
            "response": text,
        }
        if extra:
            payload.update(extra)
        return payload

    def handle_turn(self, user_input: str) -> Dict[str, Any]:
        """Advance the guided email-drafting state machine by one turn."""
        text = (user_input or "").strip()

        with self._lock:
            # Check expiration first
            if self._step != EmailFlowStep.IDLE and (time.monotonic() - self._last_activity) > FLOW_EXPIRY_SECONDS:
                self._clear_locked()

            # Cancel handling at any step
            if self._step != EmailFlowStep.IDLE and self._is_cancel(text):
                had_draft = bool(self._draft_id)
                self._clear_locked()
                msg = (
                    "Cancelled. Any saved draft remains untouched in Gmail."
                    if had_draft
                    else "Email draft cancelled."
                )
                return {"status": "success", "intent": "EMAIL_FLOW", "step": "idle", "response": msg}

            # Start new flow on trigger
            if self._step == EmailFlowStep.IDLE:
                self._reset_fields()
                self._last_activity = time.monotonic()
                # Check if user already named recipient right in trigger ("write an email to Rahul")
                m_to = re.search(r"\bto\s+([A-Za-z0-9._%+\-@ ]+?)(?:\s+about\b.*)?$", text, re.I)
                if m_to:
                    candidate_to = m_to.group(1).strip(" .,!?")
                    if candidate_to and candidate_to.lower() not in ("someone", "a friend"):
                        return self._handle_to_input(candidate_to)
                self._step = EmailFlowStep.AWAITING_TO
                return self._reply("Who is this email to?")

            self._last_activity = time.monotonic()
            step = self._step

            if step == EmailFlowStep.AWAITING_TO:
                return self._handle_to_input(text)

            if step == EmailFlowStep.AWAITING_TO_TYPED:
                return self._handle_typed_address(text, field="to")

            if step == EmailFlowStep.AWAITING_TOPIC:
                self._topic = text
                self._step = EmailFlowStep.AWAITING_DETAILS
                return self._reply("Any specific details to include, like dates, amounts, deadlines, or attachments to mention?")

            if step == EmailFlowStep.AWAITING_DETAILS:
                tl = text.lower().strip(" .!")
                self._details = "" if tl in _NO_WORDS else text
                self._step = EmailFlowStep.AWAITING_TONE
                return self._reply("What tone should I use — formal, friendly, or short? Say default for formal.")

            if step == EmailFlowStep.AWAITING_TONE:
                tl = text.lower()
                if "friendly" in tl or "casual" in tl or "warm" in tl:
                    self._tone = "friendly"
                elif "short" in tl or "brief" in tl or "concise" in tl:
                    self._tone = "short"
                else:
                    self._tone = "formal"
                self._step = EmailFlowStep.AWAITING_CC_ASK
                return self._reply("Do you need to CC anyone?")

            if step == EmailFlowStep.AWAITING_CC_ASK:
                return self._handle_cc_ask(text)

            if step == EmailFlowStep.AWAITING_CC_WHO:
                return self._handle_cc_who(text)

            if step == EmailFlowStep.AWAITING_CC_TYPED:
                return self._handle_typed_address(text, field="cc")

            if step == EmailFlowStep.AWAITING_BCC_WHO:
                return self._handle_bcc_who(text)

            if step == EmailFlowStep.AWAITING_BCC_TYPED:
                return self._handle_typed_address(text, field="bcc")

            if step == EmailFlowStep.AWAITING_SUBJECT_CONFIRM:
                tl = re.sub(r"[^a-z0-9\s]", "", text.lower()).strip()
                if tl not in _YES_WORDS and tl not in {"keep", "keep it", "ok keep", "sounds good"}:
                    self._subject = text.strip(" .")
                return self._compose_and_save_draft()

            if step == EmailFlowStep.AWAITING_MISSING_INFO:
                self._details = f"{self._details}\nExtra info: {text}".strip()
                return self._compose_and_save_draft()

            if step == EmailFlowStep.REVIEWING:
                return self._handle_review(text)

            if step == EmailFlowStep.AWAITING_EDIT:
                body, err = self._compose_body_with_cloud_llm(edit_instruction=text)
                if err and err.startswith("ERROR:"):
                    return self._reply(err.split(":", 1)[1], status="error")
                if body:
                    self._body = body
                saved, d_info = self._save_or_update_gmail_draft()
                self._step = EmailFlowStep.REVIEWING
                return self._reply(self._format_summary_and_options(saved, d_info if not saved else ""))

            if step == EmailFlowStep.CONFIRMING_SEND:
                return self._handle_confirm_send(text)

            self._clear_locked()
            return self._reply("Email flow reset.")

    def _handle_to_input(self, recipient_text: str) -> Dict[str, Any]:
        name, email, status = self.lookup_contact_email(recipient_text)
        if status == "found_email":
            self._to_name = name
            self._to_email = email
            self._step = EmailFlowStep.AWAITING_TOPIC
            return self._reply(f"Got it, emailing {name}. What is this email about?")

        self._pending_recipient_hint = name
        self._step = EmailFlowStep.AWAITING_TO_TYPED
        msg = (
            f"I found {name} in contacts without an email address. "
            if status == "missing_email"
            else f"I couldn't find {name} in contacts. "
        ) + "Please type their email address in the popup window."
        self._spawn_typed_email_dialog("to", f"Enter email address for {name}:")
        return self._reply(msg)

    def _handle_typed_address(self, typed_text: str, field: str) -> Dict[str, Any]:
        m = _EMAIL_EXTRACT_RE.search(typed_text.strip())
        addr = m.group(1).strip() if m else typed_text.strip()
        if not self.is_valid_email(addr):
            self._spawn_typed_email_dialog(field, f"Invalid format. Type a valid email for {self._pending_recipient_hint or field}:")
            return self._reply("That doesn't look like a valid email address. Please type a valid one like name@example.com.")

        self._dialog_seq += 1
        if field == "to":
            self._to_email = addr
            self._to_name = self._pending_recipient_hint or addr.split("@")[0]
            self._step = EmailFlowStep.AWAITING_TOPIC
            return self._reply(f"Got it, {addr}. What is this email about?")

        if field == "cc":
            if addr not in self._cc_emails:
                self._cc_emails.append(addr)
            return self._advance_to_subject()

        # bcc
        if addr not in self._bcc_emails:
            self._bcc_emails.append(addr)
        return self._advance_to_subject()

    def _handle_cc_ask(self, text: str) -> Dict[str, Any]:
        tl = text.lower().strip(" .!")
        if tl in _NO_WORDS:
            return self._advance_to_subject()
        if "bcc" in tl:
            rest = re.sub(r".*?\bbcc\b", "", text, flags=re.I).strip()
            if rest:
                return self._handle_bcc_who(rest)
            self._step = EmailFlowStep.AWAITING_BCC_WHO
            return self._reply("Who would you like to BCC?")

        stripped = re.sub(r"^(yes|yeah|yep|sure|please|cc)\b[\s,:-]*", "", text, flags=re.I).strip()
        if stripped and stripped.lower() not in _YES_WORDS:
            return self._handle_cc_who(stripped)

        self._step = EmailFlowStep.AWAITING_CC_WHO
        return self._reply("Who should I CC?")

    def _handle_cc_who(self, text: str) -> Dict[str, Any]:
        tl = text.lower().strip(" .!")
        if tl in _NO_WORDS:
            return self._advance_to_subject()
        if tl.startswith("bcc "):
            return self._handle_bcc_who(text[4:].strip())

        name, email, status = self.lookup_contact_email(text)
        if status == "found_email":
            if email not in self._cc_emails:
                self._cc_emails.append(email)
            return self._advance_to_subject()

        self._pending_recipient_hint = name
        self._step = EmailFlowStep.AWAITING_CC_TYPED
        self._spawn_typed_email_dialog("cc", f"Enter CC email address for {name}:")
        return self._reply(f"I need the CC email address for {name}. Please type it in the popup window.")

    def _handle_bcc_who(self, text: str) -> Dict[str, Any]:
        tl = text.lower().strip(" .!")
        if tl in _NO_WORDS:
            return self._advance_to_subject()

        name, email, status = self.lookup_contact_email(text)
        if status == "found_email":
            if email not in self._bcc_emails:
                self._bcc_emails.append(email)
            return self._advance_to_subject()

        self._pending_recipient_hint = name
        self._step = EmailFlowStep.AWAITING_BCC_TYPED
        self._spawn_typed_email_dialog("bcc", f"Enter BCC email address for {name}:")
        return self._reply(f"Please type the BCC email address for {name} in the popup window.")

    def _advance_to_subject(self) -> Dict[str, Any]:
        self._subject = self._propose_subject(self._topic)
        self._step = EmailFlowStep.AWAITING_SUBJECT_CONFIRM
        return self._reply(f"How about the subject: {self._subject}? Say yes to confirm, or say a different subject.")

    def _compose_and_save_draft(self) -> Dict[str, Any]:
        body, err = self._compose_body_with_cloud_llm()
        if err:
            if err.startswith("MISSING:"):
                q = err.split(":", 1)[1].strip()
                self._step = EmailFlowStep.AWAITING_MISSING_INFO
                return self._reply(q)
            self._clear_locked()
            return self._reply(f"Could not compose email: {err.split(':', 1)[1]}", status="error")

        self._body = body or ""
        saved, d_info = self._save_or_update_gmail_draft()
        self._step = EmailFlowStep.REVIEWING
        return self._reply(
            self._format_summary_and_options(saved, d_info if not saved else ""),
            extra={"draft_id": self._draft_id, "draft_saved": saved},
        )

    def _handle_review(self, text: str) -> Dict[str, Any]:
        tl = text.lower().strip()

        # Support BCC addition during review if user explicitly asks
        if "bcc" in tl:
            rest = re.sub(r".*?\bbcc\b", "", text, flags=re.I).strip()
            if rest:
                name, email, status = self.lookup_contact_email(rest)
                if status == "found_email":
                    if email not in self._bcc_emails:
                        self._bcc_emails.append(email)
                    saved, d_info = self._save_or_update_gmail_draft()
                    return self._reply(f"Added {email} to BCC. Say read it out, change tone, edit, send, or discard.")
            self._step = EmailFlowStep.AWAITING_BCC_WHO
            return self._reply("Who would you like to BCC?")

        if "read" in tl:
            return self._reply(f"Subject: {self._subject}. Body: {self._body}")

        if "tone" in tl or any(t in tl for t in ("formal", "friendly", "casual", "short", "shorter")):
            if "friendly" in tl or "casual" in tl:
                self._tone = "friendly"
            elif "short" in tl or "brief" in tl:
                self._tone = "short"
            elif "formal" in tl:
                self._tone = "formal"
            else:
                # Cycle tone if user only said "change tone"
                self._tone = "friendly" if self._tone == "formal" else ("short" if self._tone == "friendly" else "formal")
            body, err = self._compose_body_with_cloud_llm(edit_instruction=f"Rewrite in a {self._tone} tone.")
            if err and err.startswith("ERROR:"):
                return self._reply(err.split(":", 1)[1], status="error")
            if body:
                self._body = body
            saved, d_info = self._save_or_update_gmail_draft()
            return self._reply(f"Updated tone to {self._tone}. " + self._format_summary_and_options(saved, d_info if not saved else ""))

        if "edit" in tl or "change" in tl:
            rest = re.sub(r"^(edit|change)\s*(it|the email|to)?\s*", "", text, flags=re.I).strip()
            if rest and len(rest.split()) >= 2:
                body, err = self._compose_body_with_cloud_llm(edit_instruction=rest)
                if err and err.startswith("ERROR:"):
                    return self._reply(err.split(":", 1)[1], status="error")
                if body:
                    self._body = body
                saved, d_info = self._save_or_update_gmail_draft()
                return self._reply(self._format_summary_and_options(saved, d_info if not saved else ""))
            self._step = EmailFlowStep.AWAITING_EDIT
            return self._reply("What change should I make to the email?")

        if "discard" in tl or "delete" in tl:
            if self._draft_id:
                get_google_client().delete_draft(self._draft_id)
                print(f"[EmailFlow] Deleted draftId={self._draft_id}")
                try:
                    from Brain.outbox import get_outbox
                    get_outbox().mark_draft_ref_status(self._draft_id, "rejected", "Draft discarded by user")
                except Exception:
                    pass
            self._clear_locked()
            return {"status": "success", "intent": "EMAIL_FLOW", "step": "idle", "response": "Draft discarded."}

        if "send" in tl:
            self._step = EmailFlowStep.CONFIRMING_SEND
            return self._reply(
                f"To confirm sending this email to {self._to_name or self._to_email} with subject {self._subject}, "
                "say exactly: yes, send it."
            )

        return self._reply("Say read it out, change tone, edit, send, or discard.")

    def _handle_confirm_send(self, text: str) -> Dict[str, Any]:
        normalized = re.sub(r"[^a-z0-9\s]", "", (text or "").lower())
        normalized = " ".join(normalized.split())

        if normalized != "yes send it":
            self._step = EmailFlowStep.REVIEWING
            return self._reply("Send cancelled. Your draft is saved in Gmail. Say edit, send, or discard.")

        client = get_google_client()
        if self._draft_id:
            res = client.send_draft(self._draft_id)
        else:
            res = client.gmail_send(
                to=self._to_email,
                subject=self._subject,
                body=self._body,
                cc=", ".join(self._cc_emails),
                bcc=", ".join(self._bcc_emails),
            )

        if res.get("status") == "success":
            print(f"[EmailFlow] Sent email to={self._to_email} draftId={self._draft_id or 'direct'}")
            try:
                from Brain.outbox import get_outbox
                get_outbox().mark_draft_ref_status(self._draft_id, "done", f"Sent to {self._to_email}")
            except Exception:
                pass
            self._clear_locked()
            return {"status": "success", "intent": "EMAIL_FLOW", "step": "idle", "response": "Email sent."}

        err = res.get("error", "Send failed")
        self._step = EmailFlowStep.REVIEWING
        return self._reply(f"Could not send draft: {err}. Draft is kept.", status="error")


_email_flow_instance: Optional[EmailDraftFlow] = None
_email_flow_lock = threading.Lock()


def get_email_flow() -> EmailDraftFlow:
    """Get singleton EmailDraftFlow instance."""
    global _email_flow_instance
    with _email_flow_lock:
        if _email_flow_instance is None:
            _email_flow_instance = EmailDraftFlow()
        return _email_flow_instance


def run_cli_test():
    """Typed-input test mode (no microphone required)."""
    flow = EmailDraftFlow()
    flow.set_interactive_dialogs(False)
    print("BUDDHA Email Flow — Typed Test Mode (type 'quit' to exit)")
    print("Example: write an email\n")
    while True:
        try:
            user_text = input("You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break
        if not user_text:
            continue
        if user_text.lower() == "quit":
            break
        if not flow.is_active() and not flow.matches_trigger(user_text):
            print("BUDDHA> [Not an email-compose trigger; would route normally.]")
            continue
        res = flow.handle_turn(user_text)
        print(f"BUDDHA [{res.get('step')}]> {res.get('response')}")


if __name__ == "__main__":
    if "--cli" in sys.argv or "--test" in sys.argv:
        run_cli_test()
    else:
        run_cli_test()

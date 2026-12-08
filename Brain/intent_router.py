"""
Intent Router for BUDDHA Voice Assistant.
Routes classified intents to appropriate tool handlers or response generators.

CONNECTIONS:
    IntentRouter
    â”œâ”€â”€ ToolsRegistry         â€” 30+ registered tools
    â”œâ”€â”€ Agents/               â€” WhatsApp, Browser, RAG agents
    â”œâ”€â”€ Automations/          â€” Custom workflows, Webhooks
    â”œâ”€â”€ Laptop_Controls/      â€” System controls (brightness, volume, etc.)
    â””â”€â”€ Tools/ (via ToolsProvider) â€” universally accessible utilities
"""

import sys
import os
import re as _re
from typing import Optional, Dict, Any
import threading

# Add parent directory for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Brain.intent_engine import IntentEngine, IntentResult, get_engine
from Brain.tools_registry import ToolsRegistry, get_registry
from TextToSpeech.Fast_DF_TTS import speak

# UI integration
from shared_state import ui_buddha_message, ui_tool_message, show_results_in_popup


def _safe_print(msg: str):
    """Print safely â€” replaces unencodable characters instead of crashing."""
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode('ascii', errors='replace').decode('ascii'))


class IntentRouter:
    """
    Routes intents to appropriate handlers.
    
    Connections:
    1. ToolsRegistry    â†’ Registered tool functions (30+)
    2. Agents/          â†’ WhatsApp Agent, Browser Agent, RAG Agent
    3. Automations/     â†’ Custom workflows, Webhooks (n8n)
    4. Laptop_Controls/ â†’ System-level controls
    5. Tools/           â†’ Universal tools (weather, MCP, file, etc.)
    
    Flow:
    1. Receive IntentResult from IntentEngine
    2. Validate confidence and parameters
    3. Route to:
       - Tool Executor (for ACTION intents)
       - Agents (for agent-specific tasks)
       - Automations (for workflow/webhook triggers)
       - Laptop Controls (for system actions)
       - Response Generator (for QUERY intents)
       - Clarification Handler (for UNKNOWN intents)
    """
    
    CONFIDENCE_THRESHOLD = 0.7

    # â”€â”€ WhatsApp fast-path â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    # Matches the canonical form produced by TaskExecutor._build_chained_task_text():
    #   "whatsapp <contact> saying <message content>"
    # This bypasses LLM classification entirely â€” important when <message content>
    # contains hundreds of characters (e.g. GitHub search results with pipes).
    _WA_FAST_RE = _re.compile(
        r'^whatsapp\s+(\w+)\s+saying\s+(.+)$',
        _re.IGNORECASE | _re.DOTALL
    )
    _WA_NATURAL_RE = _re.compile(
        r'^(?:please\s+)?(?:send\s+(?:a\s+)?whatsapp(?:\s+message)?\s+to|whatsapp\s+(?:message\s+)?to)\s+([A-Za-z0-9_ .-]+?)\s+saying\s+(.+)$',
        _re.IGNORECASE | _re.DOTALL
    )

    @staticmethod
    def build_action_narration(tool_name: str, params: Optional[Dict[str, Any]] = None) -> list:
        """Deterministic zero-LLM ordered first-person narration lines for live/dry-run actions."""
        p = params or {}
        if tool_name in ("send_whatsapp", "whatsapp_chat"):
            contact = str(p.get("contact") or p.get("target") or "contact").strip()
            return [
                "Opening WhatsApp.",
                f"Finding the chat with {contact}.",
                "Typing the message.",
                "Sent.",
            ]
        if tool_name in ("gmail_send", "gmail_send_draft"):
            target = str(p.get("to") or p.get("draft_id") or "recipient").strip()
            return [
                "Opening Gmail.",
                f"Drafting the email to {target}.",
                "Sent.",
            ]
        if tool_name in ("file_delete", "drive_delete_file", "gmail_delete_draft"):
            target = str(p.get("path") or p.get("file_path") or p.get("file_id") or "item").strip()
            return [
                f"Checking {target}.",
                "Deleting item.",
                "Done.",
            ]
        if tool_name in ("webhook_post", "send_to_n8n"):
            return ["Preparing request.", "Sending post.", "Done."]
        return []

    def _try_whatsapp_fast_path(self, user_input: str):
        """
        Regex-only shortcut for WhatsApp send commands.

        Detects:
          - "whatsapp <contact> saying <message>"
          - "send a WhatsApp to <contact> saying <message>"
        Returns an IntentResult if matched, or None to fall through to LLM.
        """
        txt = (user_input or "").strip()
        m = self._WA_FAST_RE.match(txt) or self._WA_NATURAL_RE.match(txt)
        if not m:
            return None
        contact = m.group(1).strip()
        message = m.group(2).strip()
        _safe_print(f"[Router] WhatsApp fast-path matched: contact={contact}, msg_len={len(message)}")
        from Brain.intent_engine import IntentResult
        return IntentResult(
            intent="AUTOMATION_WHATSAPP",
            confidence=0.99,
            tool="send_whatsapp",
            params={"contact": contact, "message": message, "mode": "single"},
            response=None,
            raw_output="fast_path",
        )
    # â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    def __init__(self, engine: IntentEngine = None, registry: ToolsRegistry = None):
        """
        Initialize the router with connections to all subsystems.
        
        Args:
            engine: IntentEngine instance (uses global if not provided)
            registry: ToolsRegistry instance (uses global if not provided)
        """
        self.engine = engine or get_engine()
        self.registry = registry or get_registry()
        
        # Direct connections â€” lazy-loaded for fast startup
        self._tools_provider = None
        self._agents_provider = None
        self._automations_provider = None
        self._controls_provider = None
    
    @property
    def tools(self):
        """Universal tools provider â€” weather, MCP, files, simple automations."""
        if self._tools_provider is None:
            from Brain.tools_provider import get_tools
            self._tools_provider = get_tools()
        return self._tools_provider
    
    @property
    def agents(self):
        """Agents provider â€” routes to WhatsApp, Browser, RAG."""
        if self._agents_provider is None:
            from Agents.agents_provider import get_agents
            self._agents_provider = get_agents()
        return self._agents_provider
    
    @property
    def automations(self):
        """Automations provider â€” routes to workflows, webhooks."""
        if self._automations_provider is None:
            from Automations.automations_provider import get_automations
            self._automations_provider = get_automations()
        return self._automations_provider
    
    @property
    def controls(self):
        """Laptop controls provider â€” brightness, volume, WiFi, power."""
        if self._controls_provider is None:
            from Laptop_Controls.controls_provider import get_controls
            self._controls_provider = get_controls()
        return self._controls_provider
    
    def process(self, user_input: str) -> Dict[str, Any]:
        """
        Process user input end-to-end.

        Args:
            user_input: Transcribed user speech

        Returns:
            Dict with status, intent, and any results/responses
        """
        _safe_print(f"[Router] Processing: '{user_input[:100]}'")
        try:
            from Brain.router import get_latency_tracker
            get_latency_tracker().mark_start("route")
        except Exception:
            pass

        # â”€â”€ FAST PATH 1: WhatsApp chained send â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        # Must be checked FIRST â€” before any LLM call â€” so that large chained
        # payloads (GitHub results, email summaries, etc.) are dispatched to
        # the WhatsApp agent directly without confusing the JSON classifier.
        fast_wa = self._try_whatsapp_fast_path(user_input)
        if fast_wa:
            return self._handle_action(fast_wa, user_input)
        # ─────────────────────────────────────────────────────────────────────

        # ── FAST PATH 2: Guided email-drafting flow (no local LLM classify) ──
        try:
            from Brain.email_flow import get_email_flow
            ef = get_email_flow()
            if ef.is_active() or ef.matches_trigger(user_input):
                flow_res = ef.handle_turn(user_input)
                resp_text = flow_res.get("response", "")
                if resp_text:
                    speak_async(resp_text)
                return flow_res
        except Exception as _ef_err:
            _safe_print(f"[Router] Email flow error: {_ef_err}")

        # ── FAST PATH 2B: Pending 'Add repeated song to favorites?' answer ────
        try:
            from Tools.Simple_Automations.favorite_songs import get_favorite_prompt
            fpm = get_favorite_prompt()
            if fpm.is_active():
                fav_ans = fpm.handle_answer(user_input)
                try:
                    from Tools.Simple_Automations.music_player import get_music_player
                    get_music_player()._refresh_state_safe()
                except Exception:
                    pass
                resp_text = fav_ans.get("response", "")
                if resp_text:
                    speak_async(resp_text)
                return fav_ans
        except Exception as _fp_err:
            _safe_print(f"[Router] Favorite prompt error: {_fp_err}")

        # ── FAST PATH 2C: Pending Stage 1 safety approval answer ───────────
        try:
            from Brain.policy import get_approval_manager, get_policy_state
            am = get_approval_manager()
            if am.is_active():
                app_res = am.handle_answer(user_input, policy=get_policy_state())
                resp_text = app_res.get("response", "")
                if resp_text:
                    speak_async(resp_text)
                return app_res
        except Exception as _ap_err:
            _safe_print(f"[Router] Approval error: {_ap_err}")

        # ── FAST PATH 2E: Stage 2 Approval Outbox follow-ups & commands ─────
        try:
            import re as _re_ob
            from Brain.outbox import get_outbox
            ob = get_outbox()
            ul_ob = _re_ob.sub(r"[?!.]+$", "", (user_input or "").strip()).strip()
            ul_ob_l = ul_ob.lower()

            is_explicit_outbox_cmd = bool(
                ul_ob_l in ("show outbox", "open outbox", "outbox", "check outbox", "list outbox", "approve all")
                or _re_ob.match(r"^(?:approve|reject|discard|cancel|edit)\s+(?:item\s+|#)?\d+", ul_ob_l)
            )
            if ob.is_followup_active() and not (is_explicit_outbox_cmd and ob.get_followup_mode() == "confirm_item"):
                ob_res = ob.handle_followup(user_input)
                if ob_res.get("response"):
                    speak_async(ob_res["response"])
                return ob_res
            if is_explicit_outbox_cmd and ob.get_followup_mode() == "confirm_item":
                ob.reset_followup()
            if ul_ob_l in ("show outbox", "open outbox", "outbox", "check outbox", "list outbox"):
                txt = ob.format_outbox()
                show_results_in_popup("Approval Outbox", txt)
                speak_async(txt.splitlines()[0])
                return {"status": "success", "intent": "OUTBOX", "response": txt}
            if ul_ob_l == "approve all":
                res = ob.request_approve_all()
                speak_async(res["response"])
                return res
            m_app = _re_ob.match(r"^approve\s+(?:item\s+|#)?(\d+)$", ul_ob_l)
            if m_app:
                res = ob.approve(int(m_app.group(1)))
                speak_async(res["response"])
                return res
            m_rej = _re_ob.match(r"^(?:reject|discard|cancel)\s+(?:item\s+|#)?(\d+)$", ul_ob_l)
            if m_rej:
                res = ob.reject(int(m_rej.group(1)))
                speak_async(res["response"])
                return res
            m_ed = _re_ob.match(r"^edit\s+(?:item\s+|#)?(\d+)(?:\s+(?:to|with|saying)\s+(.+))?$", ul_ob, flags=_re_ob.I)
            if m_ed:
                inline = (m_ed.group(2) or "").strip()
                res = ob.request_edit(int(m_ed.group(1)), inline_text=inline)
                speak_async(res["response"])
                return res
        except Exception as _ob_err:
            _safe_print(f"[Router] Outbox error: {_ob_err}")

        # ── FAST PATH 2D: Safety commands (dry run / action log / undo) ────
        try:
            ul_s = (user_input or "").strip().lower().rstrip("?.!")
            if ul_s.startswith("dry run "):
                target_cmd = (user_input or "").strip()[8:].strip()
                return self._handle_dry_run(target_cmd)
            if ul_s in ("what did you just do", "what have you done", "recent actions", "show action log"):
                from Brain.intent_engine import IntentResult
                return self._handle_action(
                    IntentResult(intent="SYSTEM_CONTROL", confidence=1.0, tool="query_action_log", params={"mode": "recent", "limit": 5}, response=None, raw_output="stage1_log"),
                    user_input,
                )
            if ul_s in ("did that email send", "did the email send", "was the email sent"):
                from Brain.intent_engine import IntentResult
                return self._handle_action(
                    IntentResult(intent="SYSTEM_CONTROL", confidence=1.0, tool="query_action_log", params={"mode": "email"}, response=None, raw_output="stage1_email_check"),
                    user_input,
                )
            if ul_s in ("undo that", "undo last action", "undo"):
                from Brain.intent_engine import IntentResult
                return self._handle_action(
                    IntentResult(intent="SYSTEM_CONTROL", confidence=1.0, tool="undo_action", params={}, response=None, raw_output="stage1_undo"),
                    user_input,
                )
        except Exception as _s1_err:
            _safe_print(f"[Router] Stage 1 fast path error: {_s1_err}")

        # ── FAST PATH 2F: Stage 3 Speed & Model Ladder queries ─────────────
        try:
            ul_m = (user_input or "").strip().lower().rstrip("?.!")
            if ul_m in ("how fast are you", "latency", "show latency", "speed report"):
                from Brain.router import get_latency_tracker
                msg = get_latency_tracker().format_report()
                speak_async(msg)
                return {"status": "success", "intent": "SPEED_REPORT", "response": msg}
            if ul_m in ("which model are you using", "what model are you using", "current model"):
                from Brain.router import get_model_router
                msg = get_model_router().get_last_model_info()
                speak_async(msg)
                return {"status": "success", "intent": "MODEL_INFO", "response": msg}
            if ul_m in ("use the best model for this", "use strong model", "use best model"):
                from Brain.router import get_model_router
                get_model_router().set_force_strong_next(True)
                msg = "Using the strongest model next."
                speak_async(msg)
                return {"status": "success", "intent": "MODEL_OVERRIDE", "response": msg}
        except Exception as _s3_err:
            _safe_print(f"[Router] Stage 3 meta command error: {_s3_err}")

        # ── FAST PATH 2G: Stage 4 Proactive (brief me, reminders, routines) ──
        try:
            import re as _re_s4
            from Brain.routines import get_routines_manager
            from Brain.scheduler import get_scheduler
            ul_s4 = _re_s4.sub(r"[?!.]+$", "", (user_input or "").strip()).strip()
            ul_s4_l = ul_s4.lower()

            if ul_s4_l in ("brief me", "morning briefing", "give me my morning briefing", "daily briefing"):
                msg = get_scheduler().build_morning_briefing()
                show_results_in_popup("Morning Briefing", msg)
                speak_async(msg)
                return {"status": "success", "intent": "MORNING_BRIEFING", "response": msg}

            if ul_s4_l in ("list reminders", "show reminders", "my reminders"):
                res = self._handle_action(
                    IntentResult("SYSTEM_CONTROL", 1.0, "scheduler_manage", {"action": "list"}, None, "s4"),
                    user_input,
                )
                return res

            m_crem = _re_s4.match(r"^(?:cancel|delete|remove)\s+reminder\s+#?(\d+)$", ul_s4_l)
            if m_crem:
                res = self._handle_action(
                    IntentResult("SYSTEM_CONTROL", 1.0, "scheduler_manage", {"action": "cancel", "id": int(m_crem.group(1))}, None, "s4"),
                    user_input,
                )
                return res

            if ul_s4_l.startswith("remind me ") or _re_s4.match(r"^every\s+(?:\d+\s*min|monday|tuesday|wednesday|thursday|friday|saturday|sunday|day)\b", ul_s4_l):
                res = get_scheduler().parse_and_schedule(ul_s4)
                if res.get("response"):
                    speak_async(res["response"])
                return res

            if ul_s4_l in ("list routines", "show routines"):
                names = ", ".join(get_routines_manager().list_names())
                msg = f"Available routines: {names}."
                speak_async(msg)
                return {"status": "success", "intent": "ROUTINES", "response": msg}

            rmgr = get_routines_manager()
            r_name = ul_s4_l
            if r_name.startswith("run routine "):
                r_name = ul_s4[12:].strip().lower()
            if rmgr.has_routine(r_name):
                res = rmgr.run(r_name, router=self)
                if res.get("response"):
                    speak_async(res["response"])
                return res
        except Exception as _s4_err:
            _safe_print(f"[Router] Stage 4 fast path error: {_s4_err}")

        # ── FAST PATH 2H: Stage 5 Plan Gate, Background Tasks & Deep Research ──
        try:
            import re as _re_s5
            from Brain.background_tasks import get_plan_gate, get_task_runner
            from Brain.research import make_research_runner

            pg = get_plan_gate()
            if pg.is_active():
                pg_res = pg.handle_answer(user_input)
                if pg_res.get("response"):
                    speak_async(pg_res["response"])
                return pg_res

            ul_s5 = _re_s5.sub(r"[?!.]+$", "", (user_input or "").strip()).strip()
            ul_s5_l = ul_s5.lower()

            if ul_s5_l in ("no plans", "disable plans", "skip plans"):
                pg.set_no_plans(True)
                msg = "Okay, Plan Mode is disabled."
                speak_async(msg)
                return {"status": "success", "intent": "PLAN_MODE", "response": msg}

            if ul_s5_l in ("enable plans", "use plans"):
                pg.set_no_plans(False)
                msg = "Okay, Plan Mode is enabled for complex or T2+ tasks."
                speak_async(msg)
                return {"status": "success", "intent": "PLAN_MODE", "response": msg}

            if ul_s5_l in ("task status", "background task status", "show tasks", "check tasks"):
                msg = get_task_runner().status_summary()
                show_results_in_popup("Background Tasks", msg)
                speak_async(msg.splitlines()[0])
                return {"status": "success", "intent": "TASK_STATUS", "response": msg}

            m_ctask = _re_s5.match(r"^cancel\s+(?:background\s+)?task(?:\s+#?(\d+))?$", ul_s5_l)
            if m_ctask:
                tid = int(m_ctask.group(1)) if m_ctask.group(1) else None
                msg = get_task_runner().cancel(tid)
                speak_async(msg)
                return {"status": "success", "intent": "TASK_CANCEL", "response": msg}

            m_bg_res = _re_s5.match(
                r"^(?:deep\s+)?research\s+(.+?)\s+and\s+(?:tell|notify|let)\s+me\s+(?:when\s+)?(?:done|finished|ready)$",
                ul_s5,
                flags=_re_s5.I,
            ) or _re_s5.match(r"^deep\s+research\s+(.+)$", ul_s5, flags=_re_s5.I)
            if m_bg_res:
                topic = m_bg_res.group(1).strip()
                tid = get_task_runner().start_background("deep_research", topic, make_research_runner(topic), total_steps=4)
                msg = f"Started background research #{tid} on '{topic}'. Say 'task status' anytime; I'll announce when it finishes."
                speak_async(msg)
                return {"status": "success", "intent": "DEEP_RESEARCH", "task_id": tid, "response": msg}
        except Exception as _s5_err:
            _safe_print(f"[Router] Stage 5 fast path error: {_s5_err}")

        # ── FAST PATH 2I: Stage 6 FTS5 Memory Review, Chat Search, Clipboard & Personas ──
        try:
            import re as _re_s6
            from Brain.memory_store import get_memory_store

            ul_s6 = _re_s6.sub(r"[?!.]+$", "", (user_input or "").strip()).strip()
            ul_s6_l = ul_s6.lower()

            if ul_s6_l in ("show new memories", "new memories", "review memories", "pending memories"):
                msg = get_memory_store().format_new_memories()
                show_results_in_popup("Memory Review", msg)
                speak_async(msg.splitlines()[0])
                return {"status": "success", "intent": "MEMORY_REVIEW", "response": msg}

            m_keep = _re_s6.match(r"^(?:keep|approve)(?:\s+memory)?\s+#?(\d+)$", ul_s6_l)
            if m_keep:
                ok, msg = get_memory_store().keep_memory(int(m_keep.group(1)))
                speak_async(msg)
                return {"status": "success" if ok else "error", "intent": "MEMORY_KEEP", "response": msg}

            m_forget = _re_s6.match(r"^(?:forget|reject|discard)(?:\s+memory)?\s+#?(\d+)$", ul_s6_l)
            if m_forget:
                ok, msg = get_memory_store().forget_memory(int(m_forget.group(1)))
                speak_async(msg)
                return {"status": "success" if ok else "error", "intent": "MEMORY_FORGET", "response": msg}

            m_talk_y = _re_s6.match(r"^what\s+did\s+we\s+talk\s+about\s+(yesterday|today)(?:\s+about\s+(.+))?$", ul_s6_l)
            if m_talk_y:
                when_arg = m_talk_y.group(1)
                topic_arg = (m_talk_y.group(2) or "").strip()
                msg = get_memory_store().search_conversations(query=topic_arg, when=when_arg)
                show_results_in_popup("Conversation Recall", msg)
                speak_async(msg.splitlines()[0])
                return {"status": "success", "intent": "CONVERSATION_RECALL", "response": msg}

            m_talk_q = _re_s6.match(r"^what\s+did\s+we\s+(?:talk|discuss)\s+(?:about\s+)?(.+)$", ul_s6_l)
            if m_talk_q:
                topic_arg = m_talk_q.group(1).strip()
                msg = get_memory_store().search_conversations(query=topic_arg)
                show_results_in_popup("Conversation Recall", msg)
                speak_async(msg.splitlines()[0])
                return {"status": "success", "intent": "CONVERSATION_RECALL", "response": msg}

            m_clip = _re_s6.match(r"^(?:what\s+did\s+i\s+copy(?:\s+about\s+(.+))?|search\s+clipboard(?:\s+for)?\s+(.+)|clipboard\s+history)$", ul_s6_l)
            if m_clip:
                q_clip = (m_clip.group(1) or m_clip.group(2) or "").strip()
                msg = get_memory_store().search_clipboard(query=q_clip)
                show_results_in_popup("Clipboard History", msg)
                speak_async(msg.splitlines()[0])
                return {"status": "success", "intent": "CLIPBOARD_SEARCH", "response": msg}

            if ul_s6_l in ("list personas", "show personas", "which persona", "current persona"):
                ms = get_memory_store()
                msg = f"Active persona: {ms.get_active_persona().replace('_', ' ')}. Available: {', '.join(ms.list_personas())}."
                speak_async(msg)
                return {"status": "success", "intent": "PERSONA_LIST", "response": msg}

            m_persona = (
                _re_s6.match(r"^(?:switch(?:\s+persona)?\s+to|use|set)\s+(cofounder|co[- ]?founder|study\s+buddy|formal|short\s+answers|default)(?:\s+(?:mode|persona))?$", ul_s6_l)
                or _re_s6.match(r"^(?:switch\s+to\s+|set\s+|use\s+)?(cofounder|co[- ]?founder|study\s+buddy|formal|short\s+answers|default)\s+(?:persona|mode)$", ul_s6_l)
                or _re_s6.match(r"^(cofounder|co[- ]?founder|study\s+buddy|formal|short\s+answers|default)\s+persona$", ul_s6_l)
                or _re_s6.match(r"^(short\s+answers)$", ul_s6_l)
            )
            if m_persona:
                pname = m_persona.group(1).strip()
                ok, msg = get_memory_store().set_active_persona(pname)
                speak_async(msg)
                return {"status": "success" if ok else "error", "intent": "PERSONA_SWITCH", "response": msg}
        except Exception as _s6_err:
            _safe_print(f"[Router] Stage 6 fast path error: {_s6_err}")

        # ── FAST PATH 2J: Stage 7 Skills (SKILL.md) & External MCP Loader ──
        try:
            import re as _re_s7
            from Brain.intent_engine import IntentResult
            from Brain.skills_loader import get_skills_manager

            ul_s7 = _re_s7.sub(r"[?!.]+$", "", (user_input or "").strip()).strip()
            ul_s7_l = ul_s7.lower()

            if ul_s7_l in ("list skills", "show skills", "what skills do you have"):
                msg = get_skills_manager().format_skills_list()
                show_results_in_popup("Skills", msg)
                speak_async(msg.splitlines()[0])
                return {"status": "success", "intent": "SKILLS_LIST", "response": msg}

            if ul_s7_l in ("reload skills", "refresh skills", "reload mcp tools", "load mcp tools"):
                from Brain.tools_registry import get_registry
                msg = get_registry().execute("reload_skills", {})
                speak_async(str(msg))
                return {"status": "success", "intent": "SKILLS_RELOAD", "response": str(msg)}

            matched_skill = get_skills_manager().match(ul_s7)
            if matched_skill:
                def _run_skill_step(tname: str, tparams: dict, app_flag: bool):
                    return self._handle_action(
                        IntentResult(
                            intent="SKILL_STEP",
                            confidence=1.0,
                            tool=tname,
                            params=tparams,
                            response=None,
                            raw_output=user_input,
                        ),
                        f"{user_input} [{tname}]",
                        _bypass_approval=app_flag,
                    )

                sk_res = get_skills_manager().execute_skill(matched_skill, step_runner=_run_skill_step)
                if sk_res.get("response"):
                    show_results_in_popup(f"Skill: {matched_skill.name}", sk_res["response"])
                    if sk_res.get("status") != "approval_required":
                        speak_async(sk_res["response"][:220])
                return sk_res
        except Exception as _s7_err:
            _safe_print(f"[Router] Stage 7 fast path error: {_s7_err}")

        # ── FAST PATH 2K: Stage 8 Local Voiceprint & Barge-In Controls ──
        try:
            import re as _re_s8
            ul_s8 = _re_s8.sub(r"[?!.]+$", "", (user_input or "").strip()).strip().lower()
            if ul_s8 in ("enroll my voice", "enroll voice", "register my voice"):
                from Brain.tools_registry import get_registry
                msg = get_registry().execute("enroll_voice", {"action": "enroll"})
                speak_async(str(msg))
                return {"status": "success", "intent": "VOICEPRINT_ENROLL", "response": str(msg)}
            if ul_s8 in ("enable voiceprint", "turn on voiceprint"):
                from Brain.tools_registry import get_registry
                msg = get_registry().execute("enroll_voice", {"action": "enable"})
                speak_async(str(msg))
                return {"status": "success", "intent": "VOICEPRINT_ENABLE", "response": str(msg)}
            if ul_s8 in ("disable voiceprint", "turn off voiceprint"):
                from Brain.tools_registry import get_registry
                msg = get_registry().execute("enroll_voice", {"action": "disable"})
                speak_async(str(msg))
                return {"status": "success", "intent": "VOICEPRINT_DISABLE", "response": str(msg)}
            if ul_s8 in ("voiceprint status", "voice print status"):
                from Brain.tools_registry import get_registry
                msg = get_registry().execute("enroll_voice", {"action": "status"})
                speak_async(str(msg))
                return {"status": "success", "intent": "VOICEPRINT_STATUS", "response": str(msg)}
            if ul_s8 in ("voice test", "test voice", "test voices"):
                from TextToSpeech.Fast_DF_TTS import run_voice_test
                vt = run_voice_test()
                return vt
        except Exception as _s8_err:
            _safe_print(f"[Router] Stage 8 fast path error: {_s8_err}")

        # ── FAST PATH 3: Favorite song playback (prevent LLM example hallucination) ──
        try:
            from Brain.tools_registry import is_favorite_song_request
            ul = (user_input or "").lower()
            if "play" in ul and is_favorite_song_request(ul):
                from Brain.intent_engine import IntentResult
                if "youtube" in ul or "yt" in ul:
                    fav_result = IntentResult(
                        intent="PLAY_MEDIA",
                        confidence=1.0,
                        tool="play_music_youtube",
                        params={"query": "my favorite song"},
                        response=None,
                        raw_output="favorite_song_fast_path",
                    )
                else:
                    fav_result = IntentResult(
                        intent="PLAY_MEDIA",
                        confidence=1.0,
                        tool="play_music_spotify",
                        params={"title": "my favorite song"},
                        response=None,
                        raw_output="favorite_song_fast_path",
                    )
                return self._handle_action(fav_result, user_input)
        except Exception:
            pass

        # ── FAST PATH 4: Deterministic background music controls ───────────────
        try:
            import re as _re
            from Tools.Simple_Automations.music_player import get_music_player
            from Brain.intent_engine import IntentResult

            ul_clean = _re.sub(r"[^\w\s']", " ", (user_input or "").lower()).strip()
            ul_clean = _re.sub(r"\s+", " ", ul_clean)
            music_action = None

            explicit_map = {
                "pause music": "pause",
                "pause the music": "pause",
                "pause song": "pause",
                "pause the song": "pause",
                "pause playback": "pause",
                "resume music": "resume",
                "resume the music": "resume",
                "resume song": "resume",
                "resume the song": "resume",
                "unpause music": "resume",
                "unpause song": "resume",
                "continue music": "resume",
                "continue playing": "resume",
                "stop music": "stop",
                "stop the music": "stop",
                "stop song": "stop",
                "stop the song": "stop",
                "stop playing": "stop",
                "next song": "next",
                "skip song": "next",
                "skip this song": "next",
                "next track": "next",
                "play next song": "next",
                "what song is playing": "status",
                "what's playing": "status",
                "whats playing": "status",
                "current song": "status",
                "now playing": "status",
                "add this song to favorites": "add_favorite",
                "add this song to my favorites": "add_favorite",
                "add to favorites": "add_favorite",
                "add to my favorites": "add_favorite",
                "favorite this song": "add_favorite",
                "save this song to favorites": "add_favorite",
                "add current song to favorites": "add_favorite",
            }
            if ul_clean in explicit_map:
                music_action = explicit_map[ul_clean]
            elif ul_clean in ("pause", "resume", "unpause", "next", "skip") and get_music_player().is_active():
                music_action = "next" if ul_clean in ("next", "skip") else ("resume" if ul_clean == "unpause" else ul_clean)

            if music_action:
                mc_result = IntentResult(
                    intent="PLAY_MEDIA",
                    confidence=1.0,
                    tool="music_control",
                    params={"action": music_action},
                    response=None,
                    raw_output="music_control_fast_path",
                )
                return self._handle_action(mc_result, user_input)
        except Exception:
            pass

        # ── FAST PATH 5: Stage 3 ~40 zero-LLM regex commands ──────────────
        try:
            from Brain.fast_path import try_fast_path
            from Brain.router import get_latency_tracker
            fp = try_fast_path(user_input)
            if fp is not None:
                get_latency_tracker().mark_end("route")
                if fp["kind"] == "direct":
                    msg = fp["response"]
                    speak_async(msg)
                    get_latency_tracker().commit_turn()
                    return {"status": "success", "intent": fp["intent"], "response": msg, "fast_path": True}
                if fp["kind"] == "action":
                    return self._handle_action(fp["result"], user_input)
        except Exception as _fp3_err:
            _safe_print(f"[Router] Fast path error: {_fp3_err}")

        # HARDCODED RESEARCH TRIGGER (User Request: "paste teh promtp")
        if "research" in user_input.lower():
            print(f"[Router] Hardcoded keyword 'research' detected -> Forcing ChatGPT")
            # Create a synthetic result to bypass LLM classification
            from Brain.intent_engine import IntentResult
            # We use the raw input as the query since we are bypassing the LLM's query improvement
            result = IntentResult(
                intent="RESEARCH",
                confidence=1.0,
                tool="research_chatgpt",
                params={
                    "original_query": user_input, 
                    "improved_query": user_input # Pass through raw query
                },
                response=None,
                raw_output="hardcoded_research"
            )
        else:
            # Step 1: Classify intent via LLM
            try:
                from Brain.router import get_latency_tracker
                _lt = get_latency_tracker()
                _lt.mark_end("route")
                _lt.mark_start("llm")
                result = self.engine.classify(user_input)
                _lt.mark_end("llm")
            except Exception:
                result = self.engine.classify(user_input)
        
        print(f"[Router] Intent: {result.intent} (confidence: {result.confidence:.2f})")
        
        # Step 2: Route based on intent type
        if result.needs_clarification():
            return self._handle_clarification(result, user_input)
        
        if result.is_unknown():
            return self._handle_unknown(result)
        
        # Check actions FIRST (includes QUERY_WEATHER which uses real tools)
        if result.is_action():
            return self._handle_action(result, user_input)
        
        # Then handle general queries (LLM-answered)
        if result.is_query():
            return self._handle_query(result, user_input)
        
        # Fallback
        return self._handle_unknown(result)
    
    # Intent-to-Agent routing map
    AGENT_INTENTS = {
        "AUTOMATION_WHATSAPP": "whatsapp",
        "AUTOMATION_WHATSAPP_CHAT": "whatsapp",
        "BROWSER_AUTOMATION": "browser",
        "RESEARCH": "rag",
        "PHONE_CONTROL": "phone",
    }

    def _handle_dry_run(self, target_cmd: str) -> Dict[str, Any]:
        """Resolve tool, tier, and approval requirement without executing."""
        from Brain.policy import format_dry_run
        from Brain.tools_registry import is_favorite_song_request
        tl = (target_cmd or "").lower().strip()
        resolved_tool = None
        resolved_params: Dict[str, Any] = {}

        if self._try_whatsapp_fast_path(target_cmd):
            w = self._try_whatsapp_fast_path(target_cmd)
            resolved_tool, resolved_params = w.tool, w.params
        elif "play" in tl and is_favorite_song_request(tl):
            resolved_tool = "play_music_youtube" if "youtube" in tl else "play_music_spotify"
            resolved_params = {"query": "my favorite song"} if "youtube" in tl else {"title": "my favorite song"}
        elif tl.startswith(("run shell ", "shell ")):
            cmd = target_cmd.split(" ", 2)[-1] if tl.startswith("run shell ") else target_cmd.split(" ", 1)[-1]
            resolved_tool, resolved_params = "shell_run", {"command": cmd}
        elif tl.startswith("delete file "):
            resolved_tool, resolved_params = "file_delete", {"path": target_cmd[12:].strip()}
        else:
            from Brain.fast_path import try_fast_path
            fp = try_fast_path(target_cmd)
            if fp and fp["kind"] == "action":
                resolved_tool, resolved_params = fp["result"].tool, (fp["result"].params or {})
            elif fp and fp["kind"] == "direct":
                msg = f"Dry run: direct fast-path handler ({fp['intent']}) | tier T0 | no approval needed. Nothing executed."
                speak_async(msg)
                return {"status": "dry_run", "tool": fp["intent"], "tier": "T0", "needs_approval": False, "response": msg}
            else:
                res = self.engine.classify(target_cmd)
                resolved_tool, resolved_params = res.tool, (res.params or {})

        if not resolved_tool:
            msg = f"Dry run: '{target_cmd}' does not map to a tool (would answer as query)."
            speak_async(msg)
            return {"status": "dry_run", "tool": None, "response": msg}

        info = format_dry_run(resolved_tool, resolved_params)
        lines = self.build_action_narration(resolved_tool, resolved_params)
        if lines:
            from Brain.outbox import OUTBOX_REQUIRED_TOOLS, build_irreversible_confirm_prompt
            if resolved_tool in OUTBOX_REQUIRED_TOOLS:
                target = str(
                    resolved_params.get("contact")
                    or resolved_params.get("to")
                    or resolved_params.get("path")
                    or resolved_tool
                )
                confirm_line = build_irreversible_confirm_prompt(resolved_tool, target, resolved_params)
                info["confirm_prompt"] = confirm_line
            info["lines"] = lines
            info["response"] = info["response"] + "\n" + "\n".join(lines)
        speak_async(info["response"])
        return info

    def _handle_action(self, result: IntentResult, user_input: str, _bypass_approval: bool = False) -> Dict[str, Any]:
        """Execute a tool based on the intent. Enforces Stage 1 policy/taint & routes to agents."""
        tool_name = result.tool
        params = dict(result.params or {})
        try:
            from Brain.tools_registry import is_favorite_song_request
            if tool_name in ("play_music_spotify", "play_music_youtube") and is_favorite_song_request(user_input):
                if tool_name == "play_music_youtube":
                    params = {"query": "my favorite song"}
                else:
                    params = {"title": "my favorite song"}
        except Exception:
            pass
        
        print(f"[Router] Executing tool: {tool_name} with params: {params}")

        # ===== STAGE 1/2 POLICY, OUTBOX, EGRESS & APPROVAL GATE =====
        if not _bypass_approval:
            try:
                from Brain.action_log import get_action_log
                from Brain.outbox import OUTBOX_REQUIRED_TOOLS, get_outbox
                from Brain.policy import (
                    check_egress_allowed,
                    get_approval_manager,
                    get_policy_state,
                    get_tool_tier,
                    validate_delete_path,
                )
                egress_ok, egress_err = check_egress_allowed(tool_name, params)
                if not egress_ok:
                    tier_e, _ = get_tool_tier(tool_name, params)
                    get_action_log().record(tool_name, params, tier_e.label, "blocked_egress", egress_err)
                    speak_async(egress_err)
                    return {"status": "blocked", "intent": result.intent, "tool": tool_name, "error": egress_err, "response": egress_err}

                tier, _ = get_tool_tier(tool_name, params)

                # Stage 2: Route every send/post/delete action through persistent Outbox
                if tool_name in OUTBOX_REQUIRED_TOOLS:
                    from Brain.outbox import build_irreversible_confirm_prompt
                    if tool_name == "file_delete":
                        raw_p = str(params.get("path") or params.get("file_path") or "").strip()
                        p_ok, p_err, _ = validate_delete_path(raw_p)
                        if not p_ok:
                            get_action_log().record(tool_name, params, tier.label, "blocked_path", p_err)
                            speak_async(p_err)
                            return {"status": "blocked", "intent": result.intent, "tool": tool_name, "error": p_err, "response": p_err}

                    payload = dict(params)
                    payload["user_input"] = user_input
                    target = str(
                        params.get("to")
                        or params.get("contact")
                        or params.get("path")
                        or params.get("file_path")
                        or params.get("file_id")
                        or params.get("draft_id")
                        or tool_name
                    )
                    preview = str(params.get("message") or params.get("body") or params.get("subject") or target)[:140]
                    ob = get_outbox()
                    oid = ob.enqueue(
                        kind=tool_name,
                        tool=tool_name,
                        target=target,
                        payload=payload,
                        tier=tier.label,
                        subject=str(params.get("subject", "")),
                        preview=preview,
                    )
                    msg = build_irreversible_confirm_prompt(tool_name, target, payload)
                    ob.request_confirm_item(oid, msg)
                    get_action_log().record(tool_name, params, tier.label, "queued_outbox", msg)
                    speak_async(msg)
                    return {
                        "status": "queued_outbox",
                        "outbox_id": oid,
                        "intent": result.intent,
                        "tool": tool_name,
                        "tier": tier.label,
                        "narration_lines": self.build_action_narration(tool_name, params),
                        "response": msg,
                    }

                policy = get_policy_state()
                needs, reason = policy.needs_approval(tool_name, tier)
                if needs:
                    req = get_approval_manager().request(
                        tool_name=tool_name,
                        params=params,
                        tier=tier,
                        reason=reason,
                        callback=lambda: self._handle_action(result, user_input, _bypass_approval=True),
                    )
                    speak_async(req["response"])
                    return req
            except Exception as _pol_err:
                _safe_print(f"[Router] Policy gate error: {_pol_err}")
        
        # ===== AGENT ROUTING =====
        # Check if this intent should be handled by a dedicated agent
        agent_type = self.AGENT_INTENTS.get(result.intent)
        if agent_type:
            print(f"[Router] Routing to {agent_type} agent...")
            return self._route_to_agent(agent_type, user_input, result)
        
        # Check for conversational prefix/response (Emotional Intelligence)
        if result.response:
            _safe_print(f"[Router] Conversational response: {result.response}")
            speak_async(result.response)
        
        try:
            # Execute the tool (non-agent tools: weather, spotify, system, etc.)
            tool_result = self.registry.execute(tool_name, params, approved=_bypass_approval)
            
            # Special handling for tools that need conversational response (like weather)
            if tool_name == "get_weather" and isinstance(tool_result, str):
                # Generate conversational response using LLM
                response = self.engine.generate_tool_response(user_input, tool_result)
                speak_async(response)
                
                return {
                    "status": "success",
                    "intent": result.intent,
                    "tool": tool_name,
                    "params": params,
                    "result": tool_result,
                    "response": response
                }
            
            # Google Workspace tools â€” speak + show in popup UI
            elif tool_name in ["gmail_check_unread", "gmail_summarize", "gmail_search"]:
                import json
                data = json.loads(tool_result)
                if isinstance(data, list):
                    data = {"emails": data, "count": len(data), "totalUnread": len(data)}
                response = self._format_gmail_response(tool_name, data, user_input)
                speak_async(response)
                
                # Show detailed results in popup (like GitHub results)
                popup_text = self._format_gmail_popup(tool_name, data)
                if popup_text:
                    title_map = {
                        "gmail_check_unread": "ðŸ“§ Unread Emails",
                        "gmail_summarize": "ðŸ“§ Inbox Summary",
                        "gmail_search": "ðŸ“§ Email Search Results"
                    }
                    show_results_in_popup(title_map.get(tool_name, "Email"), popup_text)
                
                return {
                    "status": "success",
                    "intent": result.intent,
                    "tool": tool_name,
                    "data": data,
                    "response": response
                }
            
            elif tool_name == "calendar_today":
                import json
                data = json.loads(tool_result)
                response = self._format_calendar_response(data)
                speak_async(response)
                
                # Show calendar in popup
                popup_text = self._format_calendar_popup(data)
                if popup_text:
                    show_results_in_popup("ðŸ“… Today's Schedule", popup_text)
                
                return {
                    "status": "success",
                    "intent": result.intent,
                    "tool": tool_name,
                    "data": data,
                    "response": response
                }
            
            elif tool_name == "calendar_create_event":
                import json
                data = json.loads(tool_result) if isinstance(tool_result, str) else tool_result
                title = params.get("title", "your event")
                response = f"Done! I've added '{title}' to your calendar."
                speak_async(response)
                
                return {
                    "status": "success",
                    "intent": result.intent,
                    "tool": tool_name,
                    "data": data,
                    "response": response
                }
            
            elif tool_name == "drive_list":
                import json
                data = json.loads(tool_result)
                if isinstance(data, list):
                    data = {"files": data, "count": len(data)}
                response = self._format_drive_response(data)
                speak_async(response)
                
                return {
                    "status": "success",
                    "intent": result.intent,
                    "tool": tool_name,
                    "data": data,
                    "response": response
                }
            
            # MCP Tools - Display results in expandable popup
            elif tool_name in ["mcp_github_search", "mcp_web_search", "mcp_image_search"]:
                # Show results in the expandable panel
                title_map = {
                    "mcp_github_search": "GitHub Results",
                    "mcp_web_search": "Web Search Results",
                    "mcp_image_search": "Image Search"
                }
                title = title_map.get(tool_name, "Search Results")
                
                # Display in expandable popup
                if isinstance(tool_result, str) and len(tool_result) > 10:
                    show_results_in_popup(title, tool_result)
                    print(f"[Router] Displaying {title} in popup")
                
                return {
                    "status": "success",
                    "intent": result.intent,
                    "tool": tool_name,
                    "params": params,
                    "result": tool_result,
                    "response": tool_result,  # For chained task output extraction
                }

            elif tool_name in [
                "analyze_screen", "mic_control", "guide_ui", "click_ui",
                "gods_eye", "show_avatar", "music_control",
                "shell_run", "file_delete", "file_write", "file_move", "file_copy",
                "undo_action", "query_action_log",
                "morning_briefing", "scheduler_manage", "run_routine",
                "deep_research", "task_status", "cancel_task",
            ]:
                response = tool_result if isinstance(tool_result, str) else str(tool_result)
                speak_async(response)
                if len(response) > 90:
                    show_results_in_popup(tool_name.replace("_", " ").title(), response)
                return {
                    "status": "success",
                    "intent": result.intent,
                    "tool": tool_name,
                    "params": params,
                    "result": tool_result,
                    "response": response,
                }

            
            return {
                "status": "success",
                "intent": result.intent,
                "tool": tool_name,
                "params": params,
                "result": tool_result
            }
            
        except ValueError as e:
            error_msg = str(e)
            _safe_print(f"[Router] Tool error: {error_msg}")
            
            # Speak the error
            speak_async(f"Sorry, I couldn't complete that action. {error_msg}")
            
            return {
                "status": "error",
                "intent": result.intent,
                "tool": tool_name,
                "error": error_msg
            }
        except Exception as e:
            error_msg = str(e)
            _safe_print(f"[Router] Unexpected error: {error_msg}")
            try:
                from shared_state import set_error_state
                set_error_state(True)
            except Exception:
                pass
            from Brain.outbox import format_failure_line
            fail_line = format_failure_line(tool_name, error_msg)
            speak_async(fail_line)
            
            return {
                "status": "error",
                "intent": result.intent,
                "tool": tool_name,
                "error": error_msg,
                "response": fail_line,
            }
    
    def _route_to_agent(self, agent_type: str, user_input: str, result: IntentResult) -> Dict[str, Any]:
        """
        Route request to the appropriate agent.
        Each agent has its own LLM config and memory access.
        """
        try:
            if agent_type == "whatsapp":
                from Agents.WhatsApp_Agent.agent import get_whatsapp_agent
                agent = get_whatsapp_agent()
            elif agent_type == "browser":
                from Agents.Browser_Agent.agent import get_browser_agent
                agent = get_browser_agent()
            elif agent_type == "rag":
                from Agents.RAG_Agent.agent import get_rag_agent
                agent = get_rag_agent()
            elif agent_type == "phone":
                from Agents.Phone_Agent.agent import get_phone_agent
                agent = get_phone_agent()
            else:
                return {"status": "error", "intent": result.intent, "error": f"Unknown agent: {agent_type}"}

            print(f"[Router] [{agent.AGENT_NAME}] Processing request...")
            
            # Pass pre-parsed params from IntentEngine so agents don't have to
            # re-parse (avoids pronoun resolution failures like "him" vs "CONTACT_NAME_TWO")
            pre_parsed = result.params if result.params else {}
            agent_result = agent.process(user_input, pre_parsed=pre_parsed)

            response = agent_result.get("response", "Done.")
            success = agent_result.get("success", False)

            # Speak the response
            speak_async(response)

            return {
                "status": "success" if success else "error",
                "intent": result.intent,
                "agent": agent.AGENT_NAME,
                "response": response,
                "data": agent_result.get("data"),
            }

        except Exception as e:
            safe_err = str(e).encode('ascii', errors='replace').decode()
            print(f"[Router] Agent error: {safe_err}")
            try:
                from shared_state import set_error_state
                set_error_state(True)
            except Exception:
                pass
            msg = "That didn't finish. Agent error."
            speak_async(msg)
            return {"status": "error", "intent": result.intent, "error": safe_err, "response": msg}

    def _handle_query(self, result: IntentResult, user_input: str = "") -> Dict[str, Any]:
        """Handle a query that needs an answer."""
        # Check if LLM already provided a response
        if result.response:
            response = result.response
        else:
            # Generate answer using LLM - use original user input as fallback
            query = result.params.get("query", "") or user_input
            response = self.engine.generate_answer(query)
        
        _safe_print(f"[Router] Query response: {response[:100]}...")
        
        # Speak the response asynchronously
        speak_async(response)
        
        # Display in expandable popup for longer responses
        if len(response) > 100:
            query = result.params.get("query", "Answer")
            show_results_in_popup(f"Answer: {query[:30]}...", response)
        
        return {
            "status": "success",
            "intent": result.intent,
            "response": response
        }
    
    def _handle_unknown(self, result: IntentResult) -> Dict[str, Any]:
        """Handle unknown or low-confidence intents."""
        response = result.response or "Not sure what you need. Be more specific."
        
        _safe_print(f"[Router] Unknown intent, responding: {response}")
        
        speak_async(response)
        
        return {
            "status": "clarification_needed",
            "intent": result.intent,
            "confidence": result.confidence,
            "response": response
        }
    
    def _handle_clarification(self, result: IntentResult, original_input: str) -> Dict[str, Any]:
        """Generate and speak a clarification question."""
        clarification = self.engine.generate_clarification(original_input)
        
        _safe_print(f"[Router] Asking clarification: {clarification}")
        
        speak_async(clarification)
        
        return {
            "status": "clarification_needed",
            "intent": "UNKNOWN",
            "confidence": result.confidence,
            "response": clarification
        }
    
    def _format_gmail_response(self, tool_name: str, data: Dict, user_input: str) -> str:
        """Format Gmail data into conversational response"""
        if tool_name == "gmail_check_unread":
            count = data.get("count", 0)
            total = data.get("totalUnread", 0)
            
            if count == 0:
                return "You have no unread emails. Your inbox is clear!"
            
            emails = data.get("emails", [])
            if count == 1:
                email = emails[0]
                return f"You have 1 unread email from {email['from'].split('<')[0].strip()}, subject: {email['subject']}"
            else:
                response = f"You have {total} unread emails. "
                if count >= 3:
                    response += f"Your most recent ones are from {emails[0]['from'].split('<')[0].strip()}, {emails[1]['from'].split('<')[0].strip()}, and {emails[2]['from'].split('<')[0].strip()}."
                else:
                    senders = [e['from'].split('<')[0].strip() for e in emails]
                    response += f"They're from {', '.join(senders)}."
                return response
        
        elif tool_name == "gmail_summarize":
            # New format: local LLM summary + email data
            summary = data.get("summary", "")
            if summary:
                return summary
            
            # Fallback if no summary field
            total = data.get("totalUnread", 0)
            if total == 0:
                return "Your inbox is clean! No unread emails."
            return f"You have {total} unread emails."
        
        elif tool_name == "gmail_search":
            count = data.get("count", 0)
            query = data.get("query", "that")
            
            if count == 0:
                return f"I didn't find any emails matching {query}."
            
            emails = data.get("emails", [])
            if count == 1:
                return f"I found 1 email: {emails[0]['subject']}"
            else:
                return f"I found {count} emails about that. The most recent is: {emails[0]['subject']}"
        
        return "Email check complete."
    
    def _format_calendar_response(self, data: Dict) -> str:
        """Format Calendar data into conversational response"""
        count = data.get("count", 0)
        
        if count == 0:
            return "You have no events today. Your calendar is clear!"
        
        events = data.get("events", [])
        if count == 1:
            event = events[0]
            from datetime import datetime
            start_time = datetime.fromisoformat(event['start'].replace('Z', '+00:00'))
            return f"You have 1 event today: {event['title']} at {start_time.strftime('%I:%M %p')}."
        else:
            response = f"You have {count} events today. "
            event_list = ", ".join([e['title'] for e in events[:3]])
            response += f"They include: {event_list}"
            if count > 3:
                response += f", and {count - 3} more."
            return response
    
    def _format_drive_response(self, data: Dict) -> str:
        """Format Drive data into conversational response"""
        count = data.get("count", 0)
        
        if count == 0:
            return "I didn't find any files in your Drive."
        
        files = data.get("files", [])
        if count == 1:
            return f"I found 1 file: {files[0]['name']}."
        elif count <= 3:
            file_names = [f['name'] for f in files]
            return f"I found {count} files: {', '.join(file_names)}."
        else:
            return f"I found {count} files. The most recent are: {files[0]['name']}, {files[1]['name']}, and {files[2]['name']}."
    
    def _format_gmail_popup(self, tool_name: str, data: Dict) -> str:
        """Format Gmail data for popup UI display (rich text like GitHub results)"""
        emails = data.get("emails", [])
        if not emails:
            return ""
        
        lines = []
        for i, email in enumerate(emails, 1):
            sender = email.get("from", "Unknown").split("<")[0].strip()
            subject = email.get("subject", "(no subject)")
            date = email.get("date", "")[:10]  # Just the date part
            snippet = email.get("snippet", "")[:80]
            
            lines.append(f"{i}. {subject}")
            lines.append(f"   From: {sender}")
            if date:
                lines.append(f"   Date: {date}")
            if snippet:
                lines.append(f"   {snippet}")
            lines.append("")
        
        total = data.get("totalUnread", data.get("count", len(emails)))
        header = f"Showing {len(emails)} of {total} emails\n{'â”€' * 40}\n"
        return header + "\n".join(lines)
    
    def _format_calendar_popup(self, data: Dict) -> str:
        """Format Calendar data for popup UI display"""
        events = data.get("events", [])
        if not events:
            return ""
        
        lines = []
        for i, event in enumerate(events, 1):
            title = event.get("title", "Untitled")
            start = event.get("start", "")
            location = event.get("location", "")
            
            # Format time nicely
            time_str = ""
            if start:
                try:
                    from datetime import datetime
                    dt = datetime.fromisoformat(start.replace('Z', '+00:00'))
                    time_str = dt.strftime('%I:%M %p')
                except:
                    time_str = start[:16]
            
            lines.append(f"{i}. {title}")
            if time_str:
                lines.append(f"   Time: {time_str}")
            if location:
                lines.append(f"   Location: {location}")
            lines.append("")
        
        header = f"{len(events)} event(s) today\n{'â”€' * 40}\n"
        return header + "\n".join(lines)



def speak_async(text: str):
    """Speak text asynchronously to avoid blocking. Also sends to UI."""
    if text:
        # Send to UI
        ui_buddha_message(text)
        # Speak via TTS
        thread = threading.Thread(target=speak, args=(text,), daemon=True)
        thread.start()


# Global router instance
_router: Optional[IntentRouter] = None


def get_router() -> IntentRouter:
    """Get the global intent router instance."""
    global _router
    if _router is None:
        _router = IntentRouter()
    return _router


def process_command(user_input: str) -> Dict[str, Any]:
    """
    Main entry point for processing voice commands.
    
    Args:
        user_input: Transcribed user speech
        
    Returns:
        Dict with processing results
    """
    router = get_router()
    return router.process(user_input)


if __name__ == "__main__":
    # Test the router
    print("\nBUDDHA Intent Router Test")
    print("=" * 40)
    
    router = get_router()
    
    if not router.engine.is_available():
        print("[X] Ollama not available!")
        sys.exit(1)
    
    print("[OK] System ready")
    print("\nEnter commands to test (Ctrl+C to exit):\n")
    
    while True:
        try:
            user_input = input("You: ").strip()
            if not user_input:
                continue
            
            result = router.process(user_input)
            
            print(f"\nResult:")
            for key, value in result.items():
                print(f"  {key}: {value}")
            print()
            
        except KeyboardInterrupt:
            print("\nGoodbye!")
            break


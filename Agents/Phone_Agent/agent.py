"""
Phone Agent — Android Device Control via mobile-mcp + ADB.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from Agents.base_agent import BaseAgent
from Brain.llm_client import generate as llm_generate, has_cloud_provider
from Tools.MCP.mobile_mcp_bridge import list_connected_android_devices, run_mobile_task_sync
from buddha_config import ADDRESS_AS


class PhoneAgent(BaseAgent):
    """Autonomous Android device agent backed by @mobilenext/mobile-mcp and ADB."""

    AGENT_NAME = "Phone Agent"

    def _load_config(self):
        self.system_prompt = (
            "You are BUDDHA's Android Phone Controller using mobile-mcp tools. "
            "Never perform final payment, UPI/PIN entry, or account deletion automatically; "
            "stop and ask for confirmation before checkout or financial steps."
        )

    def _plan_next_step(
        self,
        goal: str,
        tools: List[Dict[str, Any]],
        history: List[Dict[str, Any]],
        devices: List[str],
    ) -> Dict[str, Any]:
        if not has_cloud_provider():
            return {
                "done": True,
                "message": f"{ADDRESS_AS}, Android autonomous planning works best with a cloud API key (GEMINI_API_KEY) configured in .env.",
            }

        tool_summary = [
            {"name": t["name"], "description": t["description"], "params": list((t.get("schema") or {}).get("properties", {}).keys())}
            for t in tools[:25]
        ]
        prompt = (
            f"Goal: {goal}\n"
            f"Connected Android devices: {devices}\n"
            f"Available mobile-mcp tools: {json.dumps(tool_summary, ensure_ascii=True)}\n"
            f"Step history so far: {json.dumps(history[-5:], ensure_ascii=True)}\n\n"
            "Rules:\n"
            "1. Inspect elements/screenshot first if you do not yet know coordinates or package names.\n"
            "2. If the next action would pay, confirm order, enter a PIN/UPI password, or delete data, set requires_confirmation=true and explain.\n"
            "3. When the goal is accomplished (or blocked), set done=true and provide a short spoken message.\n"
            'Return strict JSON ONLY: {"done": false, "requires_confirmation": false, "tool": "<tool_name>", "arguments": {}, "message": "<short summary>"}'
        )

        resp = llm_generate(prompt, system=self.system_prompt, json_mode=True, temperature=0.1, max_tokens=450, thinking=False)
        if resp.error or not resp.content:
            return {"done": False, "message": resp.error or "LLM planning failed"}

        m = re.search(r"\{.*\}", resp.content, re.DOTALL)
        if not m:
            return {"done": False, "message": "Planner did not return JSON"}
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return {"done": False, "message": "Invalid planner JSON"}

    def process(self, request: str, pre_parsed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        goal = (pre_parsed or {}).get("task") or request
        self.log(f"Phone task: {goal}")

        status = list_connected_android_devices()
        if not status.get("adb_installed") or not status.get("devices"):
            return {
                "success": False,
                "agent": self.AGENT_NAME,
                "response": status.get("message", "Android device not ready."),
                "data": status,
            }

        try:
            result = run_mobile_task_sync(goal, self._plan_next_step, max_steps=8)
            return {
                "success": bool(result.get("success")),
                "agent": self.AGENT_NAME,
                "response": result.get("response", "Done."),
                "data": result,
            }
        except Exception as exc:
            return {
                "success": False,
                "agent": self.AGENT_NAME,
                "response": f"Phone automation error: {exc}",
            }


_phone_agent: Optional[PhoneAgent] = None


def get_phone_agent() -> PhoneAgent:
    global _phone_agent
    if _phone_agent is None:
        _phone_agent = PhoneAgent()
    return _phone_agent

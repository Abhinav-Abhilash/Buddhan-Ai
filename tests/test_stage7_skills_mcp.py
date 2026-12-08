"""Unit tests for Stage 7: SKILL.md loader, trigger enforcement, and MCP client."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import Brain.skills_loader as sl_mod
from Brain.intent_router import IntentRouter
from Brain.policy import RiskTier, get_tool_tier
from Brain.skills_loader import SkillsManager
from Brain.tools_registry import ToolsRegistry
from Tools.MCP.mcp_client import ConfigurableMCPClient, MCPServerConfig


class Stage7SkillsMCPTests(unittest.TestCase):
    def test_01_shipped_skills_load_list_and_reload(self):
        mgr = SkillsManager()
        names = {s.name for s in mgr.list_skills()}
        self.assertTrue({"study-session", "hackathon-status", "daily-standup"}.issubset(names))
        self.assertEqual(mgr.match("please start study session").name, "study-session")
        self.assertEqual(mgr.match("hackathon status").name, "hackathon-status")
        self.assertEqual(mgr.match("daily standup").name, "daily-standup")

        with tempfile.TemporaryDirectory() as tmpdir:
            sdir = Path(tmpdir) / "skills"
            sdir.mkdir(parents=True)
            tmgr = SkillsManager(skills_dir=sdir)
            self.assertEqual(len(tmgr.list_skills()), 0)

            (sdir / "alpha").mkdir()
            (sdir / "alpha" / "SKILL.md").write_text(
                "---\nname: alpha\ndescription: Alpha skill\ntriggers: [run alpha]\nallowed_tools: [task_status]\n---\n- tool: task_status | params: {}\n",
                encoding="utf-8",
            )
            count, _ = tmgr.reload()
            self.assertEqual(count, 1)
            self.assertEqual(tmgr.match("run alpha").name, "alpha")

    def test_02_allowed_tools_and_tier_enforcement(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sdir = Path(tmpdir)
            (sdir / "bad").mkdir()
            (sdir / "bad" / "SKILL.md").write_text(
                "---\nname: bad\ndescription: Disallowed tool\ntriggers: [run bad]\nallowed_tools: [task_status]\n---\n- tool: shell_run | params: {\"command\": \"echo hi\"}\n",
                encoding="utf-8",
            )
            (sdir / "t2skill").mkdir()
            (sdir / "t2skill" / "SKILL.md").write_text(
                "---\nname: t2skill\ndescription: T2 tool check\ntriggers: [run t2skill]\nallowed_tools: [shell_run]\n---\n- tool: shell_run | params: {\"command\": \"echo hi\"}\n",
                encoding="utf-8",
            )
            tmgr = SkillsManager(skills_dir=sdir)

            res_bad = tmgr.execute_skill(tmgr.match("run bad"))
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("not in allowed_tools", res_bad["response"])

            res_t2 = tmgr.execute_skill(tmgr.match("run t2skill"))
            self.assertEqual(res_t2["status"], "approval_required")
            self.assertEqual(res_t2["tier"], "T2")

    def test_03_router_skill_commands(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sdir = Path(tmpdir)
            (sdir / "demo").mkdir()
            (sdir / "demo" / "SKILL.md").write_text(
                "---\nname: demo-skill\ndescription: Demo status\ntriggers: [demo skill]\nallowed_tools: [task_status]\n---\n- tool: task_status | params: {}\n",
                encoding="utf-8",
            )
            tmgr = SkillsManager(skills_dir=sdir)

            with patch.object(sl_mod, "get_skills_manager", return_value=tmgr), \
                 patch("Brain.intent_router.speak_async"), \
                 patch("Brain.intent_router.show_results_in_popup"):
                router = IntentRouter()
                r_list = router.process("list skills")
                self.assertIn("demo-skill", r_list["response"])

                r_exec = router.process("demo skill")
                self.assertEqual(r_exec["status"], "success")
                self.assertEqual(r_exec["skill"], "demo-skill")

                r_reload = router.process("reload skills")
                self.assertEqual(r_reload["status"], "success")

    def test_04_mcp_stdio_discovery_and_default_t2(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            srv_py = Path(tmpdir) / "mock_mcp_server.py"
            srv_py.write_text(
                """
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05"}}), flush=True)
    elif method == "tools/list":
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "tools": [{
                    "name": "echo_note",
                    "description": "Echo a note from MCP",
                    "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
                }]
            }
        }), flush=True)
    elif method == "tools/call":
        args = (req.get("params") or {}).get("arguments") or {}
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "MCP:" + str(args.get("text", ""))}]}}), flush=True)
""".strip(),
                encoding="utf-8",
            )

            cfg_env = json.dumps({
                "servers": {
                    "demo": {
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": [str(srv_py)],
                    }
                }
            })
            with patch.dict(os.environ, {"MCP_SERVERS_JSON": cfg_env}):
                client = ConfigurableMCPClient()
                reg = ToolsRegistry()
                added = client.register_into_registry(reg)
                self.assertIn("mcp_demo_echo_note", added)

                tier, _ = get_tool_tier("mcp_demo_echo_note", {"text": "hello"})
                self.assertEqual(tier, RiskTier.T2)

                out = reg.execute("mcp_demo_echo_note", {"text": "buddha"}, approved=True)
                self.assertEqual(out, "MCP:buddha")


if __name__ == "__main__":
    unittest.main()

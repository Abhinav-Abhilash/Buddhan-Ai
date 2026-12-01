"""
Direct Stdio MCP Bridge for mobile-mcp (Android Wireless/USB ADB control).

Connects directly to @mobilenext/mobile-mcp via Node.js npx using the Python MCP SDK
without requiring Docker Gateway, and checks ADB installation & connected devices.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional


def find_adb_executable() -> Optional[str]:
    """Locate adb.exe in PATH or standard Windows Android SDK / platform-tools folders."""
    on_path = shutil.which("adb")
    if on_path:
        return on_path

    local_app = os.environ.get("LOCALAPPDATA", "")
    user_profile = os.environ.get("USERPROFILE", "")
    candidates = [
        os.path.join(local_app, "Android", "Sdk", "platform-tools", "adb.exe"),
        os.path.join(user_profile, "AppData", "Local", "Android", "Sdk", "platform-tools", "adb.exe"),
        r"C:\platform-tools\adb.exe",
        r"E:\platform-tools\adb.exe",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def list_connected_android_devices() -> Dict[str, Any]:
    """Check whether adb.exe is installed and return connected/paired device serials."""
    adb = find_adb_executable()
    if not adb:
        return {
            "adb_installed": False,
            "devices": [],
            "message": (
                "Android Platform Tools (adb.exe) not found. Install Android platform-tools and add it to PATH, "
                "or enable Wireless Debugging on your Android phone and run 'adb pair' / 'adb connect'."
            ),
        }

    try:
        res = subprocess.run([adb, "devices"], capture_output=True, text=True, timeout=8)
        devices = []
        for line in (res.stdout or "").splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                devices.append(parts[0])
        return {
            "adb_installed": True,
            "adb_path": adb,
            "devices": devices,
            "message": f"Connected devices: {devices}" if devices else "No authorized Android device detected over USB/Wi-Fi ADB.",
        }
    except Exception as exc:
        return {"adb_installed": True, "adb_path": adb, "devices": [], "message": str(exc)}


async def execute_mobile_mcp_plan(
    goal: str,
    llm_step_fn,
    max_steps: int = 8,
) -> Dict[str, Any]:
    """
    Launch mobile-mcp over stdio, discover its tools, and let llm_step_fn drive
    multi-step Android actions up to max_steps.
    """
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        return {"success": False, "response": "Node.js / npx not found on PATH; cannot launch mobile-mcp."}

    adb_info = list_connected_android_devices()
    if not adb_info.get("adb_installed"):
        return {"success": False, "response": adb_info["message"]}
    if not adb_info.get("devices"):
        return {
            "success": False,
            "response": (
                "ADB is installed, but no Android device is connected. "
                "Enable Wireless Debugging (or USB Debugging) on your phone and run 'adb connect <ip:port>'."
            ),
        }

    # Ensure adb folder is on PATH for the child mobile-mcp process
    env = os.environ.copy()
    adb_dir = os.path.dirname(adb_info["adb_path"])
    if adb_dir and adb_dir not in env.get("PATH", ""):
        env["PATH"] = f"{adb_dir}{os.pathsep}{env.get('PATH', '')}"

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    pkg = os.getenv("BUDDHA_MOBILE_MCP_PKG", "@mobilenext/mobile-mcp@latest")
    server_params = StdioServerParameters(
        command=npx,
        args=["-y", pkg],
        env=env,
    )

    history: List[Dict[str, Any]] = []
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            tools = [
                {
                    "name": t.name,
                    "description": (t.description or "")[:180],
                    "schema": getattr(t, "inputSchema", {}),
                }
                for t in getattr(listed, "tools", [])
            ]

            for step in range(max_steps):
                decision = llm_step_fn(goal=goal, tools=tools, history=history, devices=adb_info["devices"])
                if not isinstance(decision, dict):
                    return {"success": False, "response": "Phone planner returned invalid decision.", "history": history}

                if decision.get("requires_confirmation"):
                    return {
                        "success": True,
                        "needs_confirmation": True,
                        "response": decision.get("message") or "Paused before sensitive or checkout action. Confirm to proceed.",
                        "history": history,
                    }

                if decision.get("done"):
                    return {
                        "success": True,
                        "response": decision.get("message") or f"Completed phone task: {goal}",
                        "history": history,
                    }

                tool_name = decision.get("tool")
                tool_args = decision.get("arguments") or {}
                if not tool_name:
                    return {"success": False, "response": decision.get("message") or "Could not determine next mobile action.", "history": history}

                call_res = await session.call_tool(tool_name, tool_args)
                content_items = []
                for item in getattr(call_res, "content", []) or []:
                    txt = getattr(item, "text", None)
                    if txt:
                        content_items.append(txt[:1500])
                obs = "\n".join(content_items) or "ok"
                history.append({"step": step + 1, "tool": tool_name, "arguments": tool_args, "observation": obs})

    return {
        "success": True,
        "response": f"Executed {len(history)} steps on Android for: {goal}",
        "history": history,
    }


def run_mobile_task_sync(goal: str, llm_step_fn, max_steps: int = 8) -> Dict[str, Any]:
    """Synchronous entry point for ToolsRegistry/PhoneAgent."""
    try:
        return asyncio.run(execute_mobile_mcp_plan(goal, llm_step_fn, max_steps=max_steps))
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(execute_mobile_mcp_plan(goal, llm_step_fn, max_steps=max_steps))
        finally:
            loop.close()

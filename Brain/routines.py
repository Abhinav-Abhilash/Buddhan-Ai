"""
YAML-Backed Routines Runner for BUDDHA (Stage 4).

Loads named action lists from DATA/routines.yaml and executes every step
through IntentRouter / ToolsRegistry so safety tiers and Outbox apply uniformly.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

_ROOT_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_ROUTINES_YAML = _ROOT_DIR / "DATA" / "routines.yaml"


class RoutinesManager:
    def __init__(self, yaml_path: Optional[Path] = None):
        self._path = yaml_path or _DEFAULT_ROUTINES_YAML
        self._lock = threading.RLock()
        self._routines: Dict[str, Dict[str, Any]] = {}
        self.reload()

    def reload(self) -> int:
        with self._lock:
            self._routines = {}
            if not self._path.exists():
                return 0
            try:
                data = yaml.safe_load(self._path.read_text(encoding="utf-8")) or {}
                raw = data.get("routines") or {}
                for k, v in raw.items():
                    if isinstance(v, dict):
                        self._routines[str(k).strip().lower()] = v
            except Exception as exc:
                print(f"[Routines] Load error: {exc}")
            return len(self._routines)

    def list_names(self) -> List[str]:
        with self._lock:
            return list(self._routines.keys())

    def has_routine(self, name: str) -> bool:
        with self._lock:
            return (name or "").strip().lower() in self._routines

    def run(self, name: str, router=None) -> Dict[str, Any]:
        key = (name or "").strip().lower()
        with self._lock:
            spec = self._routines.get(key)
        if not spec:
            avail = ", ".join(self.list_names()) or "none"
            return {"status": "error", "response": f"Unknown routine '{name}'. Available: {avail}."}

        if router is None:
            from Brain.intent_router import get_router
            router = get_router()

        from Brain.intent_engine import IntentResult

        steps = spec.get("steps") or []
        outcomes: List[str] = []
        for step in steps:
            tool = step.get("tool")
            params = dict(step.get("params") or {})
            cmd = step.get("command")
            if tool:
                res = router._handle_action(
                    IntentResult("SYSTEM_CONTROL", 1.0, tool, params, None, f"routine:{key}"),
                    f"routine {key}: {tool}",
                )
                msg = res.get("response") or res.get("result") or res.get("status")
                outcomes.append(f"{tool}: {msg}")
            elif cmd:
                res = router.process(str(cmd))
                outcomes.append(str(res.get("response") or res.get("status")))

        summary = f"Routine '{key}' finished ({len(outcomes)} step(s)). " + "; ".join(outcomes[:3])
        return {"status": "success", "routine": key, "steps": len(outcomes), "response": summary}


_routines_mgr: Optional[RoutinesManager] = None
_r_lock = threading.Lock()


def get_routines_manager() -> RoutinesManager:
    global _routines_mgr
    with _r_lock:
        if _routines_mgr is None:
            _routines_mgr = RoutinesManager()
        return _routines_mgr

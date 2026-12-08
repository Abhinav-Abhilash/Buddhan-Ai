"""
Stage 7 — SKILL.md Loader & Trigger Runner for BUDDHA.

Loads `SKILL.md` files from `skills/` (YAML frontmatter: name, description,
triggers, allowed_tools; markdown steps `- tool: <name> | params: {...}`).
Matches triggers and executes steps strictly through normal tool/tier checks,
refusing any step whose tool is outside `allowed_tools`.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_SKILLS_DIR = _PROJECT_ROOT / "skills"


@dataclass
class SkillStep:
    tool: str
    params: Dict[str, Any] = field(default_factory=dict)
    raw: str = ""


@dataclass
class SkillDefinition:
    name: str
    description: str
    triggers: List[str]
    allowed_tools: List[str]
    steps: List[SkillStep]
    path: Path
    body: str = ""


def parse_skill_markdown(path: Path) -> Optional[SkillDefinition]:
    """Parse a SKILL.md file with YAML frontmatter and structured tool steps."""
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception:
        return None

    meta: Dict[str, Any] = {}
    body = raw
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", raw, flags=re.S)
    if m:
        try:
            loaded = yaml.safe_load(m.group(1)) or {}
            if isinstance(loaded, dict):
                meta = loaded
        except Exception:
            meta = {}
        body = m.group(2)

    name = str(meta.get("name") or path.parent.name).strip()
    description = str(meta.get("description") or "").strip()

    raw_triggers = meta.get("triggers") or []
    if isinstance(raw_triggers, str):
        triggers = [t.strip().lower() for t in raw_triggers.split(",") if t.strip()]
    else:
        triggers = [str(t).strip().lower() for t in raw_triggers if str(t).strip()]

    raw_allowed = meta.get("allowed_tools") or meta.get("tools_allowed") or []
    if isinstance(raw_allowed, str):
        allowed_tools = [t.strip() for t in raw_allowed.split(",") if t.strip()]
    else:
        allowed_tools = [str(t).strip() for t in raw_allowed if str(t).strip()]

    steps: List[SkillStep] = []
    # 1. Optional frontmatter steps list
    fm_steps = meta.get("steps")
    if isinstance(fm_steps, list):
        for s in fm_steps:
            if isinstance(s, dict) and s.get("tool"):
                steps.append(SkillStep(tool=str(s["tool"]).strip(), params=dict(s.get("params") or {}), raw=str(s)))
            elif isinstance(s, str) and s.strip():
                parsed = _parse_step_line(s)
                if parsed:
                    steps.append(parsed)

    # 2. Markdown `- tool: ... | params: {...}` or `tool_name({...})`
    if not steps:
        for line in body.splitlines():
            line_s = line.strip()
            if not line_s or line_s.startswith("#"):
                continue
            parsed = _parse_step_line(line_s)
            if parsed:
                steps.append(parsed)

    if not name:
        return None
    return SkillDefinition(
        name=name,
        description=description,
        triggers=triggers,
        allowed_tools=allowed_tools,
        steps=steps,
        path=path,
        body=body.strip(),
    )


def _parse_step_line(line: str) -> Optional[SkillStep]:
    cleaned = re.sub(r"^(?:[-*]|\d+\.)\s*", "", line.strip())
    m1 = re.match(r"^tool\s*:\s*([A-Za-z0-9_]+)(?:\s*\|\s*params\s*:\s*(.+))?$", cleaned, flags=re.I)
    if m1:
        tname = m1.group(1).strip()
        p_raw = (m1.group(2) or "{}").strip()
        try:
            params = json.loads(p_raw) if p_raw else {}
            if not isinstance(params, dict):
                params = {}
        except Exception:
            params = {}
        return SkillStep(tool=tname, params=params, raw=cleaned)

    m2 = re.match(r"^`?([A-Za-z0-9_]+)\((.*)\)`?$", cleaned)
    if m2:
        tname = m2.group(1).strip()
        arg_str = m2.group(2).strip()
        params: Dict[str, Any] = {}
        if arg_str:
            try:
                if arg_str.startswith("{"):
                    params = json.loads(arg_str)
                else:
                    for part in arg_str.split(","):
                        if "=" in part:
                            k, v = part.split("=", 1)
                            params[k.strip()] = v.strip().strip("\"'")
            except Exception:
                params = {}
        return SkillStep(tool=tname, params=params, raw=cleaned)
    return None


class SkillsManager:
    """Discovers, matches, and executes SKILL.md definitions through safety tiers."""

    def __init__(self, skills_dir: Optional[Path | str] = None):
        self.skills_dir = Path(skills_dir) if skills_dir else _DEFAULT_SKILLS_DIR
        self._lock = threading.RLock()
        self._skills: Dict[str, SkillDefinition] = {}
        self.reload()

    def reload(self) -> Tuple[int, str]:
        loaded: Dict[str, SkillDefinition] = {}
        if self.skills_dir.exists():
            for md_path in sorted(self.skills_dir.rglob("SKILL.md")):
                sk = parse_skill_markdown(md_path)
                if sk:
                    loaded[sk.name] = sk
        with self._lock:
            self._skills = loaded
        names = ", ".join(sorted(loaded.keys())) or "none"
        return len(loaded), f"Loaded {len(loaded)} skill(s): {names}."

    def list_skills(self) -> List[SkillDefinition]:
        with self._lock:
            return list(self._skills.values())

    def format_skills_list(self) -> str:
        skills = self.list_skills()
        if not skills:
            return "No SKILL.md files found in skills/."
        lines = [f"Available skills ({len(skills)}):"]
        for sk in skills:
            trigs = ", ".join(sk.triggers) if sk.triggers else sk.name
            lines.append(f"- {sk.name}: {sk.description} (triggers: {trigs})")
        return "\n".join(lines)

    def match(self, user_input: str) -> Optional[SkillDefinition]:
        norm = re.sub(r"[?!.]+$", "", (user_input or "").strip()).lower()
        norm = re.sub(r"\s+", " ", norm)
        if not norm:
            return None

        best: Optional[Tuple[int, SkillDefinition]] = None
        with self._lock:
            for sk in self._skills.values():
                candidates = list(sk.triggers) + [f"run skill {sk.name.lower()}", f"skill {sk.name.lower()}"]
                for trig in candidates:
                    t_norm = re.sub(r"\s+", " ", trig.strip().lower())
                    if not t_norm:
                        continue
                    if norm == t_norm or f" {t_norm} " in f" {norm} ":
                        score = len(t_norm)
                        if best is None or score > best[0]:
                            best = (score, sk)
        return best[1] if best else None

    def execute_skill(
        self,
        skill: SkillDefinition,
        step_runner: Optional[Callable[[str, Dict[str, Any], bool], Any]] = None,
        approved: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute each step of `skill` enforcing `allowed_tools` and normal safety tiers.

        If `step_runner` is omitted, executes via `ToolsRegistry.execute` after checking
        `PolicyState.requires_approval` (raising PermissionError or returning approval_required
        when unapproved T1-tainted / T2 / T3 tools appear).
        """
        from Brain.policy import get_policy_state, get_tool_tier
        from Brain.tools_registry import get_registry

        allowed = set(skill.allowed_tools or [])
        outputs: List[str] = []

        for idx, step in enumerate(skill.steps, start=1):
            if allowed and step.tool not in allowed:
                msg = f"Blocked skill '{skill.name}' step {idx}: tool '{step.tool}' is not in allowed_tools."
                return {"status": "blocked", "skill": skill.name, "response": msg, "results": outputs}

            if step_runner is not None:
                res = step_runner(step.tool, dict(step.params), approved)
                if isinstance(res, dict) and res.get("status") in ("approval_required", "blocked", "queued_outbox", "error"):
                    return {
                        "status": res.get("status"),
                        "skill": skill.name,
                        "step": idx,
                        "response": res.get("response") or str(res),
                        "results": outputs,
                    }
                text = res.get("response", str(res)) if isinstance(res, dict) else str(res)
                outputs.append(f"{step.tool}: {text}")
            else:
                tier, _ = get_tool_tier(step.tool, step.params)
                needs_app, reason = get_policy_state().needs_approval(step.tool, tier)
                if needs_app and not approved:
                    msg = f"Skill '{skill.name}' step {idx} ({step.tool}, {tier.label}) requires approval ({reason})."
                    return {"status": "approval_required", "skill": skill.name, "tier": tier.label, "response": msg, "results": outputs}
                res = get_registry().execute(step.tool, dict(step.params), approved=approved)
                outputs.append(f"{step.tool}: {res}")

        summary = f"Completed skill '{skill.name}': " + (" | ".join(outputs) if outputs else "Done.")
        return {"status": "success", "skill": skill.name, "results": outputs, "response": summary}


_skills_manager: Optional[SkillsManager] = None
_skills_lock = threading.Lock()


def get_skills_manager() -> SkillsManager:
    global _skills_manager
    with _skills_lock:
        if _skills_manager is None:
            _skills_manager = SkillsManager()
        return _skills_manager

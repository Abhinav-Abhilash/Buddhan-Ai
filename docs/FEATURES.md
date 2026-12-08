# Buddha Extended Features & Command Reference (`best-of-buddha`)

Every new capability has a **typed-input test mode** (no microphone required), automated unit tests under `tests/`, and a one-line voice command.

---

## Typed-Input Test Mode (No Microphone)

Run any single command directly from PowerShell or start an interactive prompt:

```powershell
# Single command (quiet text output)
.\.venv\Scripts\python.exe typed_cli.py --no-tts --cmd "what time is it"

# Interactive typed REPL
.\.venv\Scripts\python.exe typed_cli.py --no-tts
```

Run the full automated regression + Stage 1–8 test suite:

```powershell
.\.venv\Scripts\python.exe -m compileall -q .
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

---

## Feature & Command Reference

### Stage 1 — Safety Core (`Brain/policy.py`, `Brain/guards.py`, `Brain/action_log.py`)
- **Deterministic Risk Tiers (`T0`–`T3`)**: Assigned in code (`TOOL_TIERS` + `classify_shell_command`), never by the LLM.
  - `T0` observe (always runs), `T1` reversible (runs unless task is tainted), `T2` consequential (`yes`, session grant allowed EXCEPT `shell_run`), `T3` destructive (`yes, <action> it`).
- **Taint & Egress Protection**: Reading emails, URLs, files, or clipboard marks the task tainted and blocks unapproved `T1+` actions; secrets/PII are blocked from web search / HTTP tools.
- **SQLite Audit Log**: `DATA/buddha_safety.db` stores masked args, tier, status, result, and timestamps.
  - Try: `"what did you just do?"`, `"did that email send?"`
- **Dry Run**: Resolve tool, tier, and approval requirement without running anything.
  - Try: `"dry run delete file notes.txt"` or `"dry run what is the weather"`
- **Safe `file_delete` & Undo Stack (last 50)**: Moves allowed files (`BUDDHA_ALLOWED_DIRS`) to `DATA/_trash/` and verifies post-action state. Refuses system roots, profile root, drive roots, `.git`, and `.env`.
  - Try: `"undo that"`
- **Loop Guard, Cloud Guard & Global Kill Switch (`Ctrl+Alt+Backspace`)**: Blocks 4th identical call and `A-B-A-B` / `A-B-C-A-B-C` cycles; redacts API keys/tokens/DB URLs/cards as `[REDACTED:type]` before cloud LLM calls; `Ctrl+Alt+Backspace` cancels tasks, clears pending approvals, and stops TTS.

### Stage 2 — Approval Outbox (`Brain/outbox.py`)
- Persistent SQLite queue (`pending` / `approved` / `rejected` / `done`) gating every send, post, or delete (`gmail_send`, `send_whatsapp`, `whatsapp_chat`, `file_delete`, etc.), plus `Brain/email_flow.py` drafts.
- `"approve all"` speaks the pending count first and asks for one explicit confirmation.
- Try: `"show outbox"`, `"approve 1"`, `"approve all"`, `"reject 2"`, `"edit 2"`

### Stage 3 — Speed & Unified Model Ladder (`Brain/fast_path.py`, `Brain/router.py`, `Brain/models.yaml`)
- **Zero-LLM Regex Fast Path**: ~35+ instant commands (time, date, battery, volume, mute, brightness, screenshot, media keys, lock screen, local IP, open/close app, weather) tolerating conversational fillers (`"hey buddha please ..."`) and falling through cleanly otherwise.
- **3-Tier Model Ladder (`fast` / `standard` / `strong`)**: Configured in `Brain/models.yaml` with model IDs read solely from `.env`; privacy mode defaults to `hybrid` (with `local_only` / `cloud`); `"use the best model for this"` escalates the next query to `strong`.
- **Provider Circuit Breaker, 80% Rate Warnings & Session Compression**: 15s timeout per provider (`BUDDHA_PROVIDER_ORDER`), skips a provider for 60s after 2 consecutive failures, summarizes oldest history past ~3000 tokens, and logs per-stage latency.
- Try: `"what time is it"`, `"how fast are you?"`, `"which model are you using?"`, `"use the best model for this"`

### Stage 4 — Proactive Scheduler, Morning Briefing & Routines (`Brain/scheduler.py`, `Brain/routines.py`, `DATA/routines.yaml`)
- **SQLite Reminders & Cron Jobs**: Supports one-shot, interval (`every N minutes`), and cron schedules in one lightweight thread.
- **Morning Briefing & Overnight Prep (~05:00)**: Once-per-day overnight summary + pending draft prep (never auto-sent) with startup catch-up if PC was off at `05:00`.
- **YAML Routines**: Named action lists (`good night`, `study mode`) routed safely through normal risk tiers.
- Try: `"remind me at 6 pm to stretch"`, `"list reminders"`, `"brief me"`, `"run routine study mode"`

### Stage 5 — Background Agents, Deep Research & Selective Plan Mode (`Brain/background_tasks.py`, `Brain/research.py`)
- **Checkpointed Background Tasks**: Survives restarts via SQLite (`bg_tasks`), announces completion by voice and Telegram (`TELEGRAM_CHAT_ID`).
- **Two-Tier Deep Research**: Plans 3–5 sub-questions, fetches & reads sources on the `fast` tier (`deep_research_read`), synthesizes cited markdown under `research/` on the `strong` tier (`deep_research_write`), and speaks a 3-sentence summary.
- **Selective Plan Mode**: Activates ONLY when a step is `T2+`, research, or long (skips harmless combos like `"open chrome and play music"`), skippable via `"no plans"` / `BUDDHA_NO_PLANS=1`.
- Try: `"research solar battery breakthroughs and tell me when done"`, `"task status"`, `"cancel task"`, `"no plans"`

### Stage 6 — SQLite FTS5 Memory, Chat Recall, Clipboard & Personas (`Brain/memory_store.py`, `personas/`)
- Dedicated `DATA/buddha_memory_fts.db` (legacy `DATA/buddha_memory.db` untouched).
- **Reviewable Memory Extraction (`standard` tier)**: Extracted facts queue as `pending` and NEVER enter prompts until approved; passwords, ID numbers, and card numbers are hard-filtered.
- **FTS5 Conversation Recall & Secret-Filtered Clipboard History (last 500)**.
- **Switchable Personas**: Stored in `personas/` (`cofounder.md` default, `default.md`, `study_buddy.md`, `formal.md`, `short_answers.md`).
- Try: `"show new memories"`, `"keep 1"`, `"forget 2"`, `"what did we talk about yesterday?"`, `"what did I copy about docker?"`, `"switch to cofounder"`, `"switch to study buddy"`

### Voice Settings, Streaming Narration & UI Orb (`TextToSpeech/Fast_DF_TTS.py`, `buddha_config.py`, `UI/`)
- Configurable `.env` TTS voice: `BUDDHA_TTS_VOICE`, `BUDDHA_TTS_RATE`, `BUDDHA_TTS_PITCH`, `BUDDHA_TTS_NARRATION_PAUSE`.
- `"voice test"` speaks one sample line per candidate Edge voice (`en-GB-RyanNeural`, `en-GB-ThomasNeural`, `en-US-GuyNeural`, `en-IN-PrabhatNeural`) plus your current voice.
- First-person action narration & Outbox confirmation (`"That can't be unsent once it's read. Shall I send it?"` -> `yes`/`no` -> `"Done."`).
- Single config dict `ORB_STATE_COLORS` in `buddha_config.py` (`idle=blue`, `listening=cyan`, `working=amber`, `speaking=green`, `error=red`) synced via `shared_state.py`.

### Stage 7 — `SKILL.md` Loader & Optional MCP Client (`Brain/skills_loader.py`, `skills/`, `Tools/MCP/mcp_client.py`)
- **Markdown Skills**: Scans `skills/**/SKILL.md` (`study-session`, `hackathon-status`, `daily-standup`), enforces `allowed_tools` + Stage 1 risk tiers.
- **Configurable External MCP Client**: Reads `BUDDHA_MCP_CONFIG` (`DATA/mcp_servers.json`) or `MCP_SERVERS_JSON` for stdio/HTTP JSON-RPC 2.0 servers; registers discovered tools defaulting to `T2`.
- Try: `"list skills"`, `"reload skills"`, `"study session"`, `"hackathon status"`, `"daily standup"`

### Stage 8 — Voice Pipeline Additions (`SpeechToText/wake_word_detector.py`, `SpeechToText/voiceprint.py`, `SpeechToText/SpeechToText_python.py`)
- **Two-Stage Wake Word**: Local NumPy RMS/ZCR/duration speech pre-gate rejects hum/clicks/silence before calling ASR confirmation.
- **Optional Local MFCC Voiceprint (`DATA/voiceprint.npz`)**: Enrolls 5 local samples and compares cosine + DTW similarity on-device (audio never sent anywhere; opt-in via `BUDDHA_VOICEPRINT_ENABLED=1`).
- **Optional Barge-In (`BUDDHA_BARGE_IN=0` default)**: Interrupts TTS immediately when speaking energy crosses `BUDDHA_BARGE_IN_RMS` (headphone-friendly).
- Try: `"enroll my voice"`, `"voiceprint status"`, `"enable voiceprint"`, `"disable voiceprint"`

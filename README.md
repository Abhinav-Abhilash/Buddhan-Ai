# Buddha — Hybrid Cloud + Local-First AI Voice Assistant

A modular personal AI assistant for Windows built with wake-word voice control (`"hey buddha"`), **Google Gemini / OpenRouter cloud free-tier inference** with **local Ollama fallback**, multimodal **screen vision**, **Windows UI Automation (`uiautomation`)**, a **PyQt6 click-through guidance overlay**, a **God's Eye 3D airspace & satellite tracker**, **Android phone control (`mobile-mcp` + ADB)**, Telegram messaging, and multi-agent automations (WhatsApp Web, Playwright browser automation, document RAG, n8n webhooks, and Google Workspace).

---

## Features

- **Hybrid Cloud + Local Multi-Brain Routing** (`Brain/`):
  - **Unified LLM Client** (`Brain/llm_client.py`): Uses **Google Gemini API** (`gemini-flash-lite-latest`, `gemini-3-flash-preview`) or **OpenRouter** when configured (~1–2s response/classification) and automatically falls back to local **Ollama** (`qwen2.5:1.5b` / `qwen3:4b` / `llama3.1:8b`) when offline or unconfigured.
  - **Primary Brain** (`Brain/primary_brain.py`): Fast conversational router with proactive weather & calendar intelligence.
  - **Intent Engine & Router** (`Brain/intent_engine.py`, `Brain/intent_router.py`): Structured JSON intent classification (`Brain/prompts.py`) dispatched across 35+ tools and agents.
  - **Secondary Brain** (`Brain/secondary_brain.py`): Deep reasoning/planning escalation (`DEEP_MODEL`).
  - **Multi-Task Queue & Model Pre-warmer** (`Brain/task_queue.py`, `Brain/model_prewarm.py`): Decomposes chained/parallel commands and pre-warms local Ollama models.
- **Wake-Word Voice Pipeline** (`SpeechToText/`, `TextToSpeech/`):
  - Listens for `"hey buddha"` (plus editable transcription variants in `buddha_config.py`), supports `"buddha stop"` mid-execution interruption, and speaks via **Edge TTS** (`TextToSpeech/Fast_DF_TTS.py`) with per-app adaptive audio ducking (`Laptop_Controls/adaptive_volume.py`).
- **Multimodal Screen Vision** (`Tools/screen_vision.py`):
  - Captures screen/window frames (`mss` / `ImageGrab`) + active window metadata (`Tools/Simple_Automations/active_window.py`) to answer *"what's on my screen?"* or *"what is this video about?"* (`analyze_screen`).
- **Windows UI Automation & App-Scoped Mic Control** (`Tools/desktop_uia.py`, `Tools/Simple_Automations/Play_Music_spotify.py`):
  - Per-monitor DPI awareness (`SetProcessDpiAwareness(2)`) and reliable window focusing (`AttachThreadInput`).
  - **App-Scoped Call/Mic Control** (`mic_control`): Supports **Discord** (`mute`/`unmute`/`deafen`/`disconnect` via UIA, cropped Vision icon check, or `Ctrl+Shift+M`/`D`), **Google Meet** (`Turn off/on microphone` UIA, Vision, or `Ctrl+D`), **WhatsApp calls**, **Zoom** (`Alt+A`), **Teams** (`Ctrl+Shift+M`), plus explicit Windows `system` (`pycaw`) mute only when requested so BUDDHA stays able to hear voice commands.
  - **Spotify Play Clicker**: Opens `spotify:search:<query>`, locates and clicks the actual search result **Play** button (or matching track row) via deep UIA, cropped Gemini Vision, and offline Spotify-green pixel-cluster fallback.
- **PyQt6 Click-Through UI Highlight Overlay** (`UI/ui_highlight_overlay.py`):
  - Finds on-screen controls (`guide_ui` via UIA coordinates or Gemini Vision bounding boxes) for questions like *"how do I export this?"* and draws a pulsing purple highlight box + floating instruction tooltip over the exact control without blocking mouse clicks.
- **God's Eye 3D Spatial Intelligence Dashboard** (`Tools/gods_eye/`):
  - Local Flask server (`http://127.0.0.1:5055`) + interactive **Globe.gl / `satellite.js`** 3D Earth HUD:
    - Live commercial airspace traffic (`adsb.lol`) over India or other regions (*"show me the airspace above India"*).
    - Haversine closest-aircraft lock-on with spoken distance/bearing/altitude telemetry and **Tactical FLIR** monochrome radar mode (*"closest airplane from my place"*).
    - Live **ISS** telemetry & orbital arc (`wheretheiss.at` + CelesTrak TLE) (*"track international space station"*).
    - Live **Starlink** satellite constellation plotting with persistent 2-hour cache (`tle.ivanstanojevic.me` + CelesTrak) (*"show me all the satellites of starlink"*).
- **Hands-Free Android Control via `mobile-mcp` + ADB** (`Tools/MCP/mobile_mcp_bridge.py`, `Agents/Phone_Agent/`):
  - Connects directly to `@mobilenext/mobile-mcp` over Node.js stdio MCP + Android Wireless/USB **ADB**, running a multi-step LLM action loop with a confirmation gate before checkout, PIN/UPI, or destructive actions.
- **Specialized Agents** (`Agents/`):
  - **WhatsApp Agent** (`Agents/WhatsApp_Agent/`): Playwright-based WhatsApp Web message drafting and reply/chat automation.
  - **Browser Agent** (`Agents/Browser_Agent/`): Playwright MCP browser automation.
  - **RAG Agent** (`Agents/RAG_Agent/`): Local PDF & document Q&A.
  - **Phone Agent** (`Agents/Phone_Agent/`): Android UI automation via `mobile-mcp`.
- **Bridges & UI**:
  - **PyQt6 UI** (`UI/voice_popup.py`, `UI/buddha_ui.py`, `UI/ui_highlight_overlay.py`).
  - **Telegram Bot** (`telegram_bot.py`): Full text mirror of the voice brain pipeline.
  - **Google Workspace Bridge** (`apps_script/buddha_bridge.gs` + `Brain/google_workspace_client.py`): Gmail, Drive, Calendar, and Sheets via Google Apps Script.
  - **n8n Webhook Bridge** (`Automations/Webhooks/n8n_bridge.py`): Flask webhook server exposing `/webhook/buddha-brain`, `/webhook/buddha-response`, and `/health`.
  - **MCP & Obsidian Tools** (`Tools/MCP/`, `Tools/obsidian_integration.py`): DuckDuckGo web search, GitHub repo lookup, configurable stdio/HTTP MCP servers (T2 default), and Markdown note creation.
- **Safety Core, Approval Outbox, Speed & Agents (`best-of-buddha`)**: Deterministic `T0`–`T3` risk tiers, taint tracking, SQLite audit log & `DATA/_trash` undo, persistent Approval Outbox, 3-tier model ladder (`Brain/models.yaml`) + provider circuit breaker, background SQLite scheduler & morning briefing, two-tier deep research (`research/`), SQLite FTS5 reviewable memory + personas (`personas/`), `SKILL.md` workflows (`skills/`), and local MFCC voiceprint + two-stage wake gate. See [FEATURES.md](docs/FEATURES.md) for the complete command list and typed-input CLI (`typed_cli.py`).

---

## Architecture Overview

```text
  Voice ("hey buddha") / input.txt / Telegram Bot / n8n Webhook
                              |
                              v
                          Buddha.py  (Per-Monitor DPI Aware)
                              |
                              v
              Automations/Automation_Brain.py
                |                       |
                v                       v
        Fast Rule Handlers      Brain/task_queue.py
                                        |
                                        v
            Brain/primary_brain.py  <-- Brain/llm_client.py (Gemini / OpenRouter / Ollama)
               |            |                  |
               v            v                  v
         IntentRouter  SecondaryBrain    Tools & Agents
                                         (Desktop UIA, Screen Vision, PyQt6 Overlay,
                                          God's Eye 3D, Phone mobile-mcp, WhatsApp,
                                          Browser, RAG, Google Workspace, MCP)
```

---

## Prerequisites & Hardware Notes

- **OS**: Windows 10 / 11 (recommended — `pywin32`, `uiautomation`, `pycaw`, `wmi`, and `winotify` target Windows).
- **Python**: Python 3.10+ (tested on Python 3.12).
- **LLM Options**:
  - **Cloud Free Tier (Recommended for ~1–2s latency + Vision)**: Set `GEMINI_API_KEY` (Google AI Studio) or `OPENROUTER_API_KEY` in `.env`.
  - **Local Ollama Fallback**: Install Ollama (`http://localhost:11434`). On CPU-only or <8 GB VRAM systems, `FAST_MODEL` and `DEEP_MODEL` default to `qwen2.5:1.5b` (customizable via `BUDDHA_FAST_MODEL` / `BUDDHA_DEEP_MODEL`). On 12 GB+ VRAM GPUs, you can use `qwen3:4b` and `llama3.1:8b`.
- **Android Control (Optional)**: Node.js (`npx` tested on v22+) + Android SDK Platform-Tools (`adb.exe`) with USB/Wireless Debugging enabled on your Android phone.
- **Audio tip**: Use **headphones** during voice sessions so speaker/TTS output does not re-trigger the microphone.

---

## Installation & Setup

### 1. Clone the repository

```bash
git clone https://github.com/Abhinav-Abhilash/Buddhan-Ai.git
cd Buddhan-Ai
```

### 2. Create a virtual environment and install dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install SpeechRecognition edge-tts pygame PyQt6 win10toast python-telegram-bot flask playwright uiautomation mss pycaw comtypes mcp openai
```

*(If you use Playwright Browser or WhatsApp Web automation, install Chromium once:)*

```powershell
playwright install chromium
```

### 3. Pull local Ollama fallback models (Optional if using Gemini/OpenRouter)

Install Ollama from [ollama.com](https://ollama.com) (or `winget install Ollama.Ollama`), start the server (`ollama serve`), and pull the models:

```powershell
ollama pull qwen2.5:1.5b
ollama pull qwen3:4b
ollama pull llama3.1:8b
```

Optional Ollama environment variables (useful for custom drives or tight RAM/VRAM):
- `OLLAMA_MODELS`: Custom folder path for downloaded model weights (e.g., `E:\Ollama\models`).
- `OLLAMA_KEEP_ALIVE`: Keep loaded models warm (e.g., `30m`).
- `OLLAMA_MAX_LOADED_MODELS`: Limit concurrent loaded models (e.g., `1`) to prevent memory pressure.

### 4. Configure environment variables

```powershell
Copy-Item .env.example .env
```

Edit `.env` with the integrations you want to enable:

| Variable | Purpose | Required? |
|---|---|---|
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | Google AI Studio key for fast ~1–2s reasoning & screen vision | Recommended |
| `OPENROUTER_API_KEY` | Optional OpenRouter key for free-tier models | Optional |
| `BUDDHA_LLM_PROVIDER` | `auto` (default), `gemini`, `openrouter`, or `ollama` | Optional |
| `BUDDHA_GEMINI_MODEL`, `BUDDHA_FAST_MODEL`, `BUDDHA_DEEP_MODEL` | Override Gemini / local Ollama models | Optional |
| `BUDDHA_LAT`, `BUDDHA_LON`, `BUDDHA_LOCATION` | Location used by weather & God's Eye nearest-plane calculation | Optional |
| `BUDDHA_GODS_EYE_PORT` | Local Flask port for God's Eye (default `5055`) | Optional |
| `BUDDHA_MOBILE_MCP_PKG` | Override `mobile-mcp` npm package (default `@mobilenext/mobile-mcp@latest`) | Optional |
| `TELEGRAM_BOT_TOKEN` | Bot token from `@BotFather` for `telegram_bot.py` | Only for Telegram |
| `APPS_SCRIPT_URL` | Web App `/exec` URL from `apps_script/buddha_bridge.gs` | Only for Google Workspace |
| `OLLAMA_HOST` | Ollama server URL (default `http://localhost:11434`) | Optional |
| `N8N_BASE_URL` | n8n instance URL (default `http://localhost:5679`) | Only for n8n bridge |
| `PG_HOST`, `PG_PORT`, `PG_DATABASE`, `PG_USER`, `PG_PASSWORD` | PostgreSQL settings (default `PG_DATABASE="buddha_memory"`) | Optional |
| `BUDDHA_NAME`, `BUDDHA_ADDRESS_AS`, `BUDDHA_WAKE_WORD` | Runtime overrides for `buddha_config.py` defaults | Optional |

### 5. Personalize in `buddha_config.py`

All identity, model, and location settings live in [`buddha_config.py`](buddha_config.py):
- `ASSISTANT_NAME`, `ADDRESS_AS`, `WAKE_WORD`, `WAKE_PHRASES`, `STOP_PHRASES`
- `LLM_PROVIDER`, `GEMINI_MODEL`, `GEMINI_VISION_MODEL`, `OPENROUTER_MODEL`, `FAST_MODEL`, `DEEP_MODEL`
- `DEFAULT_LOCATION`, `DEFAULT_LAT`, `DEFAULT_LON`, and `USER_PROFILE`

---

## Optional Integrations

### Google Workspace via Apps Script
1. Open [script.google.com](https://script.google.com) and create a new project.
2. Paste the contents of [`apps_script/buddha_bridge.gs`](apps_script/buddha_bridge.gs).
3. Click **Deploy -> New deployment -> Web app** (`Execute as: Me`, grant access as desired) and authorize permissions.
4. Copy the Web App URL into `APPS_SCRIPT_URL` inside `.env`.
5. Test connectivity with:
   ```powershell
   python Brain/google_workspace_client.py
   ```

### Telegram Bot
1. Message `@BotFather` on Telegram and run `/newbot`.
2. Set `TELEGRAM_BOT_TOKEN` in `.env`.
3. It starts automatically inside `Buddha.py`, or run standalone with `python telegram_bot.py`.

### Android Control (`mobile-mcp` + Wireless ADB)
1. Install Android SDK Platform-Tools so `adb.exe` is on your `PATH`.
2. Enable **Developer Options -> Wireless Debugging** on your Android device.
3. Pair and connect once:
   ```powershell
   adb pair <PHONE_IP>:<PAIR_PORT>
   adb connect <PHONE_IP>:<CONNECT_PORT>
   adb devices
   ```
4. Try voice commands like `"open Blinkit on my phone"` (checkout/PIN/payment steps stop for explicit confirmation).

---

## Running Buddha

### Local (Recommended on Windows)

```powershell
cd buddha
.\.venv\Scripts\Activate.ps1
python Buddha.py
```

Example voice / `input.txt` commands to try:
- **Music & Apps**: `"play starboy"`, `"play blinding lights on youtube"`, `"open chrome"`
- **App Call & Mic Control**: `"mute me in discord"`, `"unmute my discord"`, `"mute me in google meet"`, `"unmute me in whatsapp"`, `"mute me in zoom"`
- **Screen Vision & UI Guidance**: `"what is this video about?"`, `"what's on my screen?"`, `"how do I export this?"`, `"click Export"`
- **God's Eye 3D Globe**: `"show me the airspace above India"`, `"closest airplane from my place"`, `"track international space station"`, `"show me all the satellites of starlink"`
- **Android Phone Control**: `"order Dark Fantasy from Blinkit on my phone"`
- **Safety, Outbox, Speed, Research, Memory & Skills**: `"show outbox"`, `"dry run delete file test.txt"`, `"what did you just do?"`, `"brief me"`, `"research X and tell me when done"`, `"show new memories"`, `"switch to study buddy"`, `"list skills"`, `"how fast are you?"` — see [FEATURES.md](docs/FEATURES.md) and test anytime without a mic via `.\.venv\Scripts\python.exe typed_cli.py --no-tts`.

### Docker

```bash
docker-compose up --build
```

---

## Project Structure

```text
buddha/
├── Buddha.py                         # Main entry point (DPI-aware voice loop, UI popup, prewarm, Telegram)
├── buddha_config.py                  # Centralized identity, LLM provider/models, wake/stop phrases, location
├── shared_state.py                   # Thread-safe UI/TTS/interrupt state
├── telegram_bot.py                   # Telegram extension sharing the voice brain pipeline
├── notification.py                   # Windows toast alert wrapper (winotify)
├── Modelfile                         # Custom Ollama system prompt definition
├── fix_ollama_gpu.ps1                # NVIDIA CUDA env cleanup helper script
├── Dockerfile / docker-compose.yml   # Containerized runtime setup
├── .env.example                      # Environment variable template
├── requirements.txt                  # Core Python dependencies
├── Brain/
│   ├── llm_client.py                 # Unified Gemini / OpenRouter / Ollama LLM + Vision client
│   ├── primary_brain.py              # Fast conversational + proactive router
│   ├── secondary_brain.py            # Deep reasoning escalation
│   ├── intent_engine.py              # LLM intent classifier
│   ├── intent_router.py              # Intent-to-tool dispatcher
│   ├── prompts.py                    # Centralized prompt templates
│   ├── task_queue.py                 # Multi-task decomposition & parallel execution
│   ├── model_prewarm.py              # Startup GPU/RAM model warmer
│   ├── google_workspace_client.py    # Apps Script client
│   ├── tools_provider.py / tools_registry.py
│   └── tools/create_obsidian_note.py
├── Agents/
│   ├── base_agent.py / agents_provider.py
│   ├── Phone_Agent/                  # Android control agent powered by mobile-mcp
│   ├── WhatsApp_Agent/               # Playwright WhatsApp Web automation & chat bot
│   ├── Browser_Agent/                # Playwright MCP browser automation
│   └── RAG_Agent/                    # Document & PDF Q&A
├── Automations/
│   ├── Automation_Brain.py           # Command parser & rule-based fast paths
│   ├── automations_provider.py
│   ├── Custom/video_workflow.py      # Custom workspace launcher presets
│   └── Webhooks/n8n_bridge.py        # Flask n8n webhook bridge
├── SpeechToText/
│   ├── SpeechToText_python.py        # Mic listener & interrupt loop
│   ├── wake_word_detector.py         # Exact + fuzzy wake word matcher
│   └── speech_buffer.py              # Execution state & stop-command control
├── TextToSpeech/
│   ├── Fast_DF_TTS.py                # Async Edge TTS + pygame playback
│   └── TextToSpeech.py
├── Tools/
│   ├── desktop_uia.py                # Windows UI Automation + Discord/Meet/WhatsApp/Zoom/Teams mic control
│   ├── screen_vision.py              # Screenshot capture, Gemini Vision Q&A & visual UI target lookup
│   ├── gods_eye/                     # Flask + Globe.gl 3D airspace, closest plane, ISS & Starlink HUD
│   ├── MCP/                          # Docker MCP client & direct stdio mobile-mcp bridge
│   ├── Simple_Automations/           # Spotify UIA/Vision play clicker, YouTube, app/web launch, active window
│   ├── obsidian_integration.py       # Programmatic Obsidian vault notes
│   ├── create_file.py / weather.py
├── Laptop_Controls/
│   ├── adaptive_volume.py / volume_config.py
│   └── controller.py / controls_provider.py
├── UI/
│   ├── ui_highlight_overlay.py       # PyQt6 transparent click-through glowing button highlight overlay
│   ├── voice_popup.py                # Compact floating wake-word/results popup
│   └── buddha_ui.py                  # Full conversation status window
├── apps_script/
│   └── buddha_bridge.gs              # Google Apps Script bridge code
└── DATA/
    ├── app_data.py / web_data.py
    └── contacts.json                 # Local contact mapping
```

---

## Troubleshooting

- **Clicks miss buttons on 125% / 150% Windows Display Scaling**:
  - `Buddha.py` and `Tools/desktop_uia.py` enable `SetProcessDpiAwareness(2)` at startup; make sure you launch via `python Buddha.py` rather than running old scripts without DPI awareness.
- **Spotify or Discord buttons aren't exposed to Windows UIA**:
  - Electron apps often hide UIA trees unless accessibility is triggered. Both `Play_Music_spotify.py` and `desktop_uia.py` automatically fall back to cropped Gemini Vision detection (`GEMINI_API_KEY`), offline Spotify-green pixel detection, and focused app shortcuts (`Ctrl+Shift+M` in Discord, `Ctrl+D` in Google Meet).
- **Local Ollama times out on CPU**:
  - Set `GEMINI_API_KEY` or `OPENROUTER_API_KEY` in `.env` for ~1–2s cloud inference (`BUDDHA_LLM_PROVIDER=auto`), or keep `BUDDHA_FAST_MODEL=qwen2.5:1.5b` for CPU execution.
- **Repeated / self-triggered commands**:
  - Wear headphones so speaker/TTS output does not feed back into the microphone.
- **Wake word misses `"hey buddha"`**:
  - Check what speech recognition heard in the terminal (`[API: ...] Heard: '...'`) and add that transcription string to `WAKE_PHRASES` in `buddha_config.py`.

---

## Privacy & Data Handling

- **Configurable execution**: Runs purely locally when `BUDDHA_LLM_PROVIDER=ollama` (or with no cloud keys set); when `GEMINI_API_KEY` / `OPENROUTER_API_KEY` is configured, prompts and on-demand screen captures for `analyze_screen` / UI target lookups are sent to that provider.
- **Secrets protection**: `.env`, `credentials.json`, `token.json`, `service_account.json`, `.venv/`, `DATA/gods_eye_starlink.json`, and local `.db`/history logs are excluded via `.gitignore`. Never commit `.env`.
- **Active window monitor**: `Tools/Simple_Automations/active_window.py` keeps window/browser context in RAM only; you can disable it by removing `start_window_monitor()` in `Buddha.py`.

---

## Credits

- **Buddhan-Ai** by Abhinav Abhilash (`@Abhinav-Abhilash`) and AntiGravity Contributors.
- Inspired by open-source assistant architectures including `pranithvelar/Jarvis` (MIT), `ankitjha67/JARVIS` (MIT), and `open-jarvis/OpenJarvis` (Apache-2.0). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

---

## License

MIT License — see [LICENSE](LICENSE).

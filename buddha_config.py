"""Centralized configuration for BUDDHA personal assistant."""

import os
from dotenv import load_dotenv

load_dotenv()

# Assistant identity
ASSISTANT_NAME = os.getenv("BUDDHA_NAME", "BUDDHA")

# LLM provider & models
# "auto" prefers Gemini/OpenRouter cloud free tiers when API keys exist, then falls back to local Ollama
LLM_PROVIDER = os.getenv("BUDDHA_LLM_PROVIDER", "auto").strip().lower()
GEMINI_MODEL = os.getenv("BUDDHA_GEMINI_MODEL", "gemini-flash-lite-latest")
GEMINI_VISION_MODEL = os.getenv("BUDDHA_GEMINI_VISION_MODEL", "gemini-flash-lite-latest")
OPENROUTER_MODEL = os.getenv("BUDDHA_OPENROUTER_MODEL", "nvidia/nemotron-3-nano-30b-a3b:free")
FAST_MODEL = os.getenv("BUDDHA_FAST_MODEL", "qwen2.5:1.5b")
DEEP_MODEL = os.getenv("BUDDHA_DEEP_MODEL", "qwen2.5:1.5b")

# How BUDDHA addresses the user
ADDRESS_AS = os.getenv("BUDDHA_ADDRESS_AS", "Abhinav")

# Primary wake word and accepted speech-recognition mishearing variants
WAKE_WORD = os.getenv("BUDDHA_WAKE_WORD", "hey buddha")
WAKE_PHRASES = [
    "hey buddha",
    "buddha",
    "buda",
    "budda",
    "bhuddha",
    "booda",
    "hey buda",
    "hey budda",
    "hey bhuddha",
    "hey booda",
    "hay buddha",
    "hi buddha",
]

# Stop phrases to interrupt active tasks/speech
STOP_PHRASES = [
    "buddha stop",
    "buda stop",
    "budda stop",
    "bhuddha stop",
    "hey buddha stop",
    "buddha halt",
    "buddha cancel",
    "buddha abort",
    "buddha shut up",
]

# Default location and user profile for personalization
DEFAULT_LOCATION = os.getenv("BUDDHA_LOCATION", "Kochi, Kerala, India")
DEFAULT_LAT = float(os.getenv("BUDDHA_LAT", "9.9312"))
DEFAULT_LON = float(os.getenv("BUDDHA_LON", "76.2673"))

USER_PROFILE = {
    "name": ADDRESS_AS,
    "full_name": "Abhinav Abhilash",
    "city": "Kochi",
    "education": "first year BCA student at Jain University Kochi",
    "role": "fullstack ai developer",
    "os": "Windows 11",
    "interests": "building AI and websites",
    "hobbies": "Coding, playing games (Minecraft, Valorant, Roblox)",
    "favorite_songs": ["Rehbarra", "Naina by Aayu"],
    "language": "English",
}

# UI Orb State Colours (single source of truth for VoicePopup + BuddhaOrb)
ORB_STATE_COLORS = {
    "idle": "#3b82f6",       # blue
    "listening": "#06b6d4",  # cyan
    "working": "#f59e0b",    # amber
    "speaking": "#22c55e",   # green
    "error": "#ef4444",      # red
}


def get_orb_color(state: str) -> str:
    """Resolve orb hex color from ORB_STATE_COLORS, mapping aliases like 'processing' -> 'working'."""
    key = (state or "idle").strip().lower()
    if key == "processing":
        key = "working"
    return ORB_STATE_COLORS.get(key, ORB_STATE_COLORS["idle"])

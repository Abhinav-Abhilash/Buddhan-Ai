"""
Backwards-compatible import shim for UI.buddha_ui.
Preserves any legacy `from UI.jarvis_ui import ...` callers without breaking imports.
"""

from UI.buddha_ui import (  # noqa: F401
    BuddhaOrb,
    BuddhaState,
    BuddhaWindow,
    ChatMessage,
    Colors,
    MessageWidget,
    add_message,
    is_running,
    set_state,
    start_buddha_ui,
)

JarvisWindow = BuddhaWindow
start_jarvis_ui = start_buddha_ui

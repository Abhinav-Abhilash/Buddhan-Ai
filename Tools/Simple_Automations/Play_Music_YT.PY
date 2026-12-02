"""
Real Background Music Playback Entrypoint (YouTube query alias) for BUDDHA.

Streams audio directly in background via yt-dlp + ffplay without opening
browser tabs or hijacking mouse/keyboard focus.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from Tools.Simple_Automations.music_player import get_music_player


def play_music_on_youtube(Song_name: str) -> str:
    """Stream requested song in background via yt-dlp + ffplay."""
    return get_music_player().play(Song_name)


if __name__ == "__main__":
    while True:
        x = input("Song name: ").strip()
        if x:
            print(play_music_on_youtube(x))

"""
Real Background Music Playback Entrypoint for BUDDHA.

Replaces GUI coordinate/pixel clicking with direct yt-dlp + ffplay background
audio streaming via Tools.Simple_Automations.music_player.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from Tools.Simple_Automations.music_player import get_music_player


def play_music_on_spotify(song_name: str) -> str:
    """Stream requested song in background via yt-dlp + ffplay (no UI clicking)."""
    return get_music_player().play(song_name)


if __name__ == "__main__":
    while True:
        x = input("Song name: ").strip()
        if x:
            print(play_music_on_spotify(x))

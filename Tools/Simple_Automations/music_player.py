"""
Real Background Music Player for BUDDHA.

Resolves tracks directly via yt-dlp (no browser tabs, no mouse movement,
no UI/pixel clicking) and streams audio in an isolated ffplay subprocess so
it never conflicts with BUDDHA's pygame-based TTS voice output and works with
BUDDHA's adaptive volume ducking.

Syncs state to DATA/music_state.json and launches the PyQt6 Now-Playing
player window (UI/music_player_ui.py) so playback has a real desktop UI
with artwork, live progress, and working Play/Pause/Next/Stop controls.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

import psutil

try:
    import yt_dlp
except ImportError:
    yt_dlp = None


_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DATA_DIR = os.path.join(_ROOT_DIR, "DATA")
_STATE_FILE = os.path.join(_DATA_DIR, "music_state.json")
_CMD_FILE = os.path.join(_DATA_DIR, "music_cmd.json")
_UI_SCRIPT = os.path.join(_ROOT_DIR, "UI", "music_player_ui.py")

_FFPLAY_FALLBACKS = (
    r"E:\tools\ffmpeg\ffmpeg-9.1-full_build\bin\ffplay.exe",
    r"C:\ffmpeg\bin\ffplay.exe",
)


def _find_ffplay() -> Optional[str]:
    found = shutil.which("ffplay")
    if found and os.path.exists(found):
        return found
    for candidate in _FFPLAY_FALLBACKS:
        if os.path.exists(candidate):
            return candidate
    return None


def _pick_best_candidate(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Order flat YouTube search entries, preferring normal song durations (45s-600s)."""
    valid = [e for e in entries if e and (e.get("id") or e.get("url") or e.get("webpage_url"))]
    songs = [e for e in valid if 45 <= (e.get("duration") or 0) <= 600]
    others = [e for e in valid if e not in songs]
    return songs + others


def _write_json_atomic(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, path)


class BackgroundMusicPlayer:
    """Thread-safe audio streamer backed by yt-dlp + ffplay + synced desktop UI."""

    def __init__(self, auto_launch_ui: Optional[bool] = None):
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._ui_proc: Optional[subprocess.Popen] = None
        self._paused: bool = False
        self._generation: int = 0
        self._current_track: Optional[Dict[str, Any]] = None
        self._queue: List[Dict[str, Any]] = []
        self._volume: int = 85
        self._elapsed_before_pause: float = 0.0
        self._segment_started_at: float = 0.0
        self._last_cmd_seq: float = time.time()
        try:
            if os.path.isfile(_CMD_FILE):
                with open(_CMD_FILE, "r", encoding="utf-8") as f:
                    prev_ts = float((json.load(f) or {}).get("ts") or 0)
                self._last_cmd_seq = max(self._last_cmd_seq, prev_ts)
        except Exception:
            pass
        self._cmd_thread_started: bool = False
        if auto_launch_ui is None:
            self._auto_launch_ui = os.getenv("BUDDHA_MUSIC_UI", "1").strip().lower() not in ("0", "false", "no")
        else:
            self._auto_launch_ui = bool(auto_launch_ui)

    def _current_elapsed_locked(self) -> float:
        if not self._current_track:
            return 0.0
        if self._paused or self._segment_started_at <= 0.0:
            return max(0.0, self._elapsed_before_pause)
        return max(0.0, self._elapsed_before_pause + (time.time() - self._segment_started_at))

    def _write_state_locked(self) -> None:
        track = self._current_track or {}
        fav_prompt = None
        try:
            from Tools.Simple_Automations.favorite_songs import get_favorite_prompt
            fav_prompt = get_favorite_prompt().get_pending_ui_payload()
        except Exception:
            fav_prompt = None

        if self.is_active():
            status = "paused" if self._paused else "playing"
        elif fav_prompt:
            status = "prompt"
        else:
            status = "stopped"

        payload = {
            "status": status,
            "generation": self._generation,
            "title": track.get("title", ""),
            "artist": track.get("artist", ""),
            "duration": float(track.get("duration") or 0),
            "thumbnail": track.get("thumbnail", ""),
            "webpage_url": track.get("webpage_url", ""),
            "elapsed": round(self._current_elapsed_locked(), 2),
            "queue_remaining": len(self._queue),
            "favorite_prompt": fav_prompt,
            "updated_at": time.time(),
        }
        try:
            _write_json_atomic(_STATE_FILE, payload)
        except Exception:
            pass

    def _refresh_state_safe(self) -> None:
        with self._lock:
            self._write_state_locked()

    def _ensure_ui_window_locked(self) -> None:
        if not self._auto_launch_ui or not os.path.isfile(_UI_SCRIPT):
            return
        if self._ui_proc is not None and self._ui_proc.poll() is None:
            return
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._ui_proc = subprocess.Popen(
                [sys.executable, _UI_SCRIPT],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            print(f"[MusicPlayer] Could not launch player window: {exc}")

    def _ensure_cmd_listener_locked(self) -> None:
        if self._cmd_thread_started:
            return
        self._cmd_thread_started = True
        t = threading.Thread(target=self._poll_ui_commands, daemon=True)
        t.start()

    def _poll_ui_commands(self) -> None:
        while True:
            time.sleep(0.18)
            try:
                if not os.path.isfile(_CMD_FILE):
                    continue
                with open(_CMD_FILE, "r", encoding="utf-8") as f:
                    cmd = json.load(f)
                ts = float(cmd.get("ts") or 0)
                if ts <= self._last_cmd_seq:
                    continue
                self._last_cmd_seq = ts
                action = str(cmd.get("action") or "").strip().lower()
                if action == "pause":
                    self.pause()
                elif action == "resume":
                    self.resume()
                elif action == "toggle":
                    self.toggle_pause()
                elif action == "next":
                    self.next_track()
                elif action == "stop":
                    self.stop()
                elif action in ("fav_yes", "fav_no"):
                    from Tools.Simple_Automations.favorite_songs import get_favorite_prompt
                    ans = "yes" if action == "fav_yes" else "no"
                    res = get_favorite_prompt().handle_answer(ans)
                    self._refresh_state_safe()
                    msg = res.get("response")
                    if msg:
                        try:
                            from TextToSpeech.Fast_DF_TTS import speak
                            threading.Thread(target=speak, args=(msg,), daemon=True).start()
                        except Exception:
                            pass
            except Exception:
                pass

    def _search_tracks(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        if yt_dlp is None:
            raise RuntimeError("yt-dlp is not installed in this Python environment.")

        clean_q = (query or "").strip()
        if not clean_q:
            return []

        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "noplaylist": True,
            "skip_download": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{clean_q}", download=False)
        raw_entries = (info or {}).get("entries") or []
        return _pick_best_candidate(raw_entries)

    def _resolve_stream(self, track: Dict[str, Any]) -> Dict[str, Any]:
        if yt_dlp is None:
            raise RuntimeError("yt-dlp is not installed in this Python environment.")

        target_url = track.get("webpage_url") or track.get("url")
        if not target_url and track.get("id"):
            target_url = f"https://www.youtube.com/watch?v={track['id']}"
        if not target_url:
            raise RuntimeError("Track entry missing URL.")

        opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "noplaylist": True,
            "skip_download": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target_url, download=False)

        stream_url = (info or {}).get("url")
        if not stream_url:
            raise RuntimeError("Could not extract audio stream URL.")

        headers = (info or {}).get("http_headers") or {}
        thumbs = (info or {}).get("thumbnails") or track.get("thumbnails") or []
        thumb_url = (info or {}).get("thumbnail") or (thumbs[-1].get("url") if thumbs else "")
        return {
            "id": (info or {}).get("id") or track.get("id") or "",
            "title": (info or {}).get("title") or track.get("title") or "Unknown Track",
            "artist": (info or {}).get("artist") or (info or {}).get("uploader") or track.get("uploader") or "",
            "duration": (info or {}).get("duration") or track.get("duration") or 0,
            "thumbnail": thumb_url or "",
            "webpage_url": (info or {}).get("webpage_url") or target_url,
            "stream_url": stream_url,
            "user_agent": headers.get("User-Agent", ""),
        }

    def _kill_proc_locked(self):
        proc = self._proc
        self._proc = None
        self._paused = False
        self._elapsed_before_pause = 0.0
        self._segment_started_at = 0.0
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    psutil.Process(proc.pid).resume()
                except Exception:
                    pass
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    proc.kill()
        except Exception:
            pass

    def _start_ffplay(self, resolved: Dict[str, Any], generation: int):
        ffplay = _find_ffplay()
        if not ffplay:
            raise RuntimeError("ffplay executable not found.")

        cmd = [
            ffplay,
            "-nodisp",
            "-autoexit",
            "-loglevel",
            "quiet",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "3",
            "-volume",
            str(self._volume),
        ]
        if resolved.get("user_agent"):
            cmd.extend(["-user_agent", resolved["user_agent"]])
        cmd.append(resolved["stream_url"])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )

        with self._lock:
            if generation != self._generation:
                try:
                    proc.terminate()
                except Exception:
                    pass
                return False
            self._kill_proc_locked()
            self._proc = proc
            self._paused = False
            self._current_track = resolved
            self._elapsed_before_pause = 0.0
            self._segment_started_at = time.time()
            self._write_state_locked()
            self._ensure_cmd_listener_locked()
            self._ensure_ui_window_locked()

        watcher = threading.Thread(
            target=self._watch_track_end,
            args=(proc, generation),
            daemon=True,
        )
        watcher.start()
        return True

    def _watch_track_end(self, proc: subprocess.Popen, generation: int):
        try:
            rc = proc.wait()
        except Exception:
            return

        with self._lock:
            if generation != self._generation:
                return
            self._proc = None
            self._paused = False
            finished_track = self._current_track
            has_next = bool(self._queue)
            if rc != 0:
                if not has_next:
                    self._current_track = None
                    self._write_state_locked()
                return

        # Natural track completion: track repeat plays & ask if user hears it repeatedly
        if finished_track:
            try:
                from Tools.Simple_Automations.favorite_songs import (
                    PROMPT_TTL_SECONDS,
                    get_favorite_prompt,
                )
                fpm = get_favorite_prompt()
                stat = fpm.record_completed_play(
                    finished_track.get("title", ""),
                    finished_track.get("artist", ""),
                    finished_track.get("id", ""),
                )
                if stat.get("should_prompt"):
                    done_evt = threading.Event()
                    question = fpm.start_prompt(
                        song_title=stat["clean_title"],
                        artist=finished_track.get("artist", ""),
                        play_count=stat["play_count"],
                        key=stat.get("key", ""),
                        on_resolved=lambda _: (self._refresh_state_safe(), done_evt.set()),
                    )
                    with self._lock:
                        if generation == self._generation:
                            self._write_state_locked()
                            self._ensure_ui_window_locked()
                    try:
                        from TextToSpeech.Fast_DF_TTS import speak
                        speak(question)
                    except Exception:
                        pass
                    done_evt.wait(timeout=PROMPT_TTL_SECONDS)
                    if not fpm.is_active():
                        self._refresh_state_safe()
            except Exception as exc:
                print(f"[MusicPlayer] Favorite repeat check error: {exc}")

        with self._lock:
            if generation != self._generation:
                return
            if not self._queue:
                self._current_track = None
                self._write_state_locked()
                return

        self.next_track()

    def is_active(self) -> bool:
        """Return True if a track is currently playing or paused."""
        with self._lock:
            return bool(self._proc is not None and self._proc.poll() is None)

    def play(self, query: str) -> str:
        """Search for query via yt-dlp, stream in background, and open player UI."""
        clean_q = (query or "").strip()
        if not clean_q:
            return "No song name provided."

        ffplay = _find_ffplay()
        if not ffplay:
            return "Audio playback failed: ffplay was not found on this machine."
        if yt_dlp is None:
            return "Audio playback failed: yt-dlp is not installed."

        with self._lock:
            self._generation += 1
            gen = self._generation
            self._kill_proc_locked()
            self._queue = []
            self._current_track = None

        try:
            candidates = self._search_tracks(clean_q, limit=5)
        except Exception as exc:
            return f"Could not search for '{clean_q}': {exc}"

        if not candidates:
            return f"No audio results found for '{clean_q}'."

        first = candidates[0]
        rest = candidates[1:]
        try:
            resolved = self._resolve_stream(first)
        except Exception as exc:
            return f"Could not load audio stream for '{clean_q}': {exc}"

        with self._lock:
            if gen != self._generation:
                return "Playback superseded by a newer request."
            self._queue = list(rest)

        started = self._start_ffplay(resolved, gen)
        if not started:
            return "Playback superseded by a newer request."

        title = resolved["title"]
        artist = resolved.get("artist")
        if artist and artist.lower() not in title.lower():
            print(f"[MusicPlayer] Playing '{title}' by {artist}")
            return f"Playing '{title}' by {artist}."
        print(f"[MusicPlayer] Playing '{title}'")
        return f"Playing '{title}'."

    def pause(self) -> str:
        with self._lock:
            if not self.is_active():
                return "No music is currently playing."
            if self._paused:
                return "Music is already paused."
            try:
                psutil.Process(self._proc.pid).suspend()
                self._elapsed_before_pause = self._current_elapsed_locked()
                self._segment_started_at = 0.0
                self._paused = True
                self._write_state_locked()
                title = (self._current_track or {}).get("title") or "current track"
                return f"Paused '{title}'."
            except Exception as exc:
                return f"Could not pause music: {exc}"

    def resume(self) -> str:
        with self._lock:
            if not self.is_active():
                return "No music is currently loaded."
            if not self._paused:
                title = (self._current_track or {}).get("title") or "music"
                return f"'{title}' is already playing."
            try:
                psutil.Process(self._proc.pid).resume()
                self._segment_started_at = time.time()
                self._paused = False
                self._write_state_locked()
                title = (self._current_track or {}).get("title") or "current track"
                return f"Resumed '{title}'."
            except Exception as exc:
                return f"Could not resume music: {exc}"

    def toggle_pause(self) -> str:
        with self._lock:
            if self._paused:
                return self.resume()
            return self.pause()

    def stop(self) -> str:
        with self._lock:
            was_active = self.is_active() or self._current_track is not None
            self._generation += 1
            self._queue = []
            self._current_track = None
            self._kill_proc_locked()
            self._write_state_locked()
        if was_active:
            return "Stopped music playback."
        return "No music is currently playing."

    def next_track(self) -> str:
        with self._lock:
            if not self._queue:
                return "No more tracks in the queue."
            self._generation += 1
            gen = self._generation
            self._kill_proc_locked()
            next_entry = self._queue.pop(0)

        try:
            resolved = self._resolve_stream(next_entry)
        except Exception as exc:
            with self._lock:
                if gen == self._generation and self._queue:
                    return self.next_track()
            return f"Could not play next track: {exc}"

        started = self._start_ffplay(resolved, gen)
        if not started:
            return "Playback superseded."
        return f"Playing next track: '{resolved['title']}'."

    def now_playing(self) -> str:
        with self._lock:
            if not self.is_active() or not self._current_track:
                return "Nothing is currently playing."
            state = "Paused" if self._paused else "Playing"
            title = self._current_track.get("title", "Unknown Track")
            artist = self._current_track.get("artist")
            if artist and artist.lower() not in title.lower():
                return f"{state}: '{title}' by {artist}."
            return f"{state}: '{title}'."

    def add_current_to_favorites(self) -> str:
        with self._lock:
            track = self._current_track
            if not track:
                return "No song is currently playing to add to favorites."
            title = track.get("title", "")
            artist = track.get("artist", "")
        from Tools.Simple_Automations.favorite_songs import add_song_to_favorites, is_already_favorite
        if is_already_favorite(title, artist):
            return f"'{title}' is already in your favorites."
        ok, clean = add_song_to_favorites(title, artist)
        return f"Added {clean} to your favorites." if ok else "Could not add song to favorites."


_player_instance: Optional[BackgroundMusicPlayer] = None
_player_lock = threading.Lock()


def get_music_player() -> BackgroundMusicPlayer:
    """Get global thread-safe BackgroundMusicPlayer singleton."""
    global _player_instance
    with _player_lock:
        if _player_instance is None:
            _player_instance = BackgroundMusicPlayer()
        return _player_instance

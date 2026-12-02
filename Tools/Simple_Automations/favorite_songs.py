"""
Song Repeat Tracker & Automatic Favorite-Suggestion Manager for BUDDHA.

Tracks completed song plays in DATA/song_history.json. Once a non-favorite
song is heard repeatedly (default: 3 completed plays; configurable via
BUDDHA_FAV_REPEAT_THRESHOLD), prepares a short confirmation prompt so BUDDHA
asks after the song finishes and adds it to MemoryManager + USER_PROFILE
automatically upon confirmation.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DATA_DIR = os.path.join(_ROOT_DIR, "DATA")
_HISTORY_FILE = os.path.join(_DATA_DIR, "song_history.json")

DEFAULT_REPEAT_THRESHOLD = int(os.getenv("BUDDHA_FAV_REPEAT_THRESHOLD", "3"))
PROMPT_TTL_SECONDS = 25.0

_YES_WORDS = {
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "add it", "add",
    "please", "do it", "go ahead", "yes please", "definitely", "of course",
}
_NO_WORDS = {
    "no", "nope", "nah", "skip", "don't", "do not", "never mind",
    "nevermind", "no thanks", "not now", "cancel",
}

_NOISE_PATTERNS = (
    r"\([^)]*(?:official|video|audio|lyric|lyrical|hd|4k|full song|feat\.?|ft\.?)[^)]*\)",
    r"\[[^\]]*(?:official|video|audio|lyric|lyrical|hd|4k|full song|feat\.?|ft\.?)[^\]]*\]",
    r"\|.*$",
)


def clean_song_title(raw_title: str, artist: str = "") -> str:
    """Normalize noisy YouTube video titles into a clean playable song title."""
    t = (raw_title or "").strip()
    t = t.strip("‘’'\"")
    for pat in _NOISE_PATTERNS:
        t = re.sub(pat, "", t, flags=re.IGNORECASE).strip()
    # Handle "Title : Artist" or "Title - Artist" suffixes
    t = re.sub(r"\s*[:\-–]\s*$", "", t).strip()
    t = re.sub(r"\s{2,}", " ", t).strip("‘’'\" -:")
    if not t:
        t = (raw_title or "").strip()

    clean_artist = (artist or "").strip()
    # Strip trailing ": Artist" if it duplicates uploader/artist
    if clean_artist:
        m = re.match(r"^(.*?)\s*[:\-–]\s*(.+)$", t)
        if m and m.group(2).strip().lower() in clean_artist.lower():
            t = m.group(1).strip("‘’'\" ")
            if clean_artist.lower() not in t.lower():
                return f"{t} by {clean_artist}"
    return t


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _parse_favorites_list() -> List[str]:
    favs: List[str] = []
    try:
        from Brain.Memory.memory_manager import get_memory
        mm = get_memory()
        if mm.is_available():
            for row in mm.get_all():
                k = (row.get("key") or "").lower()
                if "favorite_song" in k or "favourite_song" in k:
                    val = (row.get("value") or "").strip()
                    for part in re.split(r"\s*(?:,|;|\band\b)\s*", val, flags=re.I):
                        p = part.strip(" .\"'")
                        if p and p not in favs:
                            favs.append(p)
    except Exception:
        pass
    if not favs:
        try:
            from buddha_config import USER_PROFILE
            raw = USER_PROFILE.get("favorite_songs") or []
            if isinstance(raw, str):
                favs = [p.strip() for p in raw.split(",") if p.strip()]
            else:
                favs = [str(p).strip() for p in raw if str(p).strip()]
        except Exception:
            pass
    return favs


def is_already_favorite(title: str, artist: str = "") -> bool:
    """Return True if song closely matches an already saved favorite."""
    clean = clean_song_title(title, artist)
    base_only = re.sub(r"\s+by\s+.*$", "", clean, flags=re.I).strip()
    targets = [_norm_key(clean), _norm_key(base_only), _norm_key(title)]
    targets = [t for t in targets if t]
    if not targets:
        return False

    for fav in _parse_favorites_list():
        fn = _norm_key(fav)
        fav_base = _norm_key(re.sub(r"\s+by\s+.*$", "", fav, flags=re.I))
        for tgt in targets:
            if tgt == fn or tgt == fav_base:
                return True
            if (len(tgt) >= 4 and len(fav_base) >= 4) and (tgt in fav_base or fav_base in tgt):
                return True
            if SequenceMatcher(None, tgt, fav_base).ratio() >= 0.84:
                return True
    return False


def add_song_to_favorites(song_title: str, artist: str = "") -> Tuple[bool, str]:
    """Persist song_title into MemoryManager (DATA/buddha_memory.db) and USER_PROFILE."""
    clean = clean_song_title(song_title, artist)
    if not clean:
        return False, "No song title to add."

    existing = _parse_favorites_list()
    if not is_already_favorite(clean, artist):
        existing.append(clean)

    joined = ", ".join(existing)
    try:
        from Brain.Memory.memory_manager import get_memory
        mm = get_memory()
        if mm.is_available():
            mm.store("preference", "favorite_song", joined, source="user", confidence=0.99)
    except Exception as exc:
        print(f"[FavoriteSongs] MemoryManager store failed: {exc}")

    try:
        from buddha_config import USER_PROFILE
        USER_PROFILE["favorite_songs"] = list(existing)
    except Exception:
        pass

    return True, clean


class FavoritePromptManager:
    """Tracks repeat plays and manages pending 'add to favorites?' confirmations."""

    def __init__(self, history_path: Optional[str] = None, threshold: Optional[int] = None):
        self._lock = threading.RLock()
        self._history_path = history_path or _HISTORY_FILE
        self._threshold = max(2, int(threshold or DEFAULT_REPEAT_THRESHOLD))
        self._pending_song: str = ""
        self._pending_artist: str = ""
        self._pending_key: str = ""
        self._pending_question: str = ""
        self._asked_at: float = 0.0
        self._spoken_at: float = 0.0
        self._question_seq: int = 0
        self._window_opened_seq: int = -1
        self._on_resolved_cb = None

    def _load_history(self) -> Dict[str, Dict[str, Any]]:
        try:
            if os.path.isfile(self._history_path):
                with open(self._history_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save_history(self, data: Dict[str, Dict[str, Any]]) -> None:
        os.makedirs(os.path.dirname(self._history_path), exist_ok=True)
        tmp = f"{self._history_path}.tmp.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self._history_path)

    def record_completed_play(
        self,
        raw_title: str,
        artist: str = "",
        track_id: str = "",
    ) -> Dict[str, Any]:
        """Increment play count after a song finishes and decide whether to ask user."""
        clean = clean_song_title(raw_title, artist)
        key = _norm_key(track_id) or _norm_key(re.sub(r"\s+by\s+.*$", "", clean, flags=re.I))
        if not key:
            return {"should_prompt": False, "play_count": 0, "clean_title": clean}

        with self._lock:
            hist = self._load_history()
            rec = hist.get(key) or {
                "title": clean,
                "artist": artist,
                "play_count": 0,
                "declined": False,
                "added": False,
            }
            rec["title"] = clean
            if artist:
                rec["artist"] = artist
            rec["play_count"] = int(rec.get("play_count") or 0) + 1
            rec["last_played_at"] = time.time()

            already_fav = is_already_favorite(raw_title, artist)
            if already_fav:
                rec["added"] = True

            hist[key] = rec
            self._save_history(hist)

            should_prompt = (
                rec["play_count"] >= self._threshold
                and not already_fav
                and not rec.get("declined")
                and not rec.get("added")
            )
            return {
                "should_prompt": should_prompt,
                "play_count": rec["play_count"],
                "clean_title": clean,
                "key": key,
            }

    def start_prompt(
        self,
        song_title: str,
        artist: str = "",
        play_count: int = 3,
        key: str = "",
        on_resolved=None,
    ) -> str:
        """Activate pending yes/no favorite prompt and return the question text."""
        clean = clean_song_title(song_title, artist)
        question = (
            f"You've played {clean} {play_count} times now. "
            "Should I add it to your favorites?"
        )
        with self._lock:
            self._pending_song = clean
            self._pending_artist = artist
            self._pending_key = key or _norm_key(re.sub(r"\s+by\s+.*$", "", clean, flags=re.I))
            self._pending_question = question
            self._asked_at = time.monotonic()
            self._spoken_at = 0.0
            self._question_seq += 1
            self._window_opened_seq = -1
            self._on_resolved_cb = on_resolved
        return question

    def is_active(self) -> bool:
        with self._lock:
            if not self._pending_song:
                return False
            if (time.monotonic() - self._asked_at) > PROMPT_TTL_SECONDS:
                self._clear_locked()
                return False
            return True

    def get_pending_ui_payload(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self.is_active():
                return None
            return {
                "title": self._pending_song,
                "question": self._pending_question,
            }

    def ensure_post_tts_window(self, window_seconds: float = 20.0) -> Optional[float]:
        """Start the 20s no-wake-word window once TTS ends; return remaining seconds."""
        with self._lock:
            if not self.is_active():
                return None
            if self._window_opened_seq != self._question_seq:
                self._window_opened_seq = self._question_seq
                self._spoken_at = time.monotonic()
            rem = window_seconds - (time.monotonic() - self._spoken_at)
            return rem if rem > 0.25 else None

    def is_echo_of_question(self, text: str) -> bool:
        with self._lock:
            q = self._pending_question.lower()
        tl = (text or "").strip().lower()
        if not tl or not q:
            return False
        if SequenceMatcher(None, tl, q).ratio() >= 0.65:
            return True
        if "add it to your favorites" in tl or "should i add it to your favorites" in tl:
            return True
        return False

    def handle_answer(self, user_input: str) -> Dict[str, Any]:
        """Process yes/no answer from voice, CLI, or UI button click."""
        tl = re.sub(r"[^a-z\s]", "", (user_input or "").lower()).strip()
        with self._lock:
            if not self.is_active():
                return {"status": "error", "intent": "MUSIC_FAVORITE", "response": "No pending favorite suggestion."}

            song = self._pending_song
            artist = self._pending_artist
            key = self._pending_key
            cb = self._on_resolved_cb

            is_yes = tl in _YES_WORDS or any(w in tl for w in ("yes", "yeah", "yep", "sure", "add it", "add this"))
            is_no = tl in _NO_WORDS or any(w in tl for w in ("no", "nope", "nah", "dont", "do not", "skip", "cancel"))

            if not is_yes and not is_no:
                return {
                    "status": "success",
                    "intent": "MUSIC_FAVORITE",
                    "response": f"Say yes to add {song} to favorites, or no to skip.",
                }

            hist = self._load_history()
            rec = hist.get(key) or {"title": song, "artist": artist, "play_count": self._threshold}

            if is_yes and not is_no:
                ok, added_name = add_song_to_favorites(song, artist)
                rec["added"] = bool(ok)
                rec["declined"] = False
                hist[key] = rec
                self._save_history(hist)
                self._clear_locked()
                msg = f"Added {added_name} to your favorites." if ok else "Could not save favorite song."
                decision = "added"
            else:
                rec["declined"] = True
                hist[key] = rec
                self._save_history(hist)
                self._clear_locked()
                msg = f"Okay, I won't add {song} to your favorites."
                decision = "declined"

        if cb:
            try:
                cb(decision)
            except Exception:
                pass
        return {"status": "success", "intent": "MUSIC_FAVORITE", "decision": decision, "response": msg}

    def reset(self) -> None:
        with self._lock:
            self._clear_locked()

    def _clear_locked(self) -> None:
        self._pending_song = ""
        self._pending_artist = ""
        self._pending_key = ""
        self._pending_question = ""
        self._asked_at = 0.0
        self._spoken_at = 0.0
        self._on_resolved_cb = None


_fav_prompt_instance: Optional[FavoritePromptManager] = None
_fav_prompt_lock = threading.Lock()


def get_favorite_prompt() -> FavoritePromptManager:
    global _fav_prompt_instance
    with _fav_prompt_lock:
        if _fav_prompt_instance is None:
            _fav_prompt_instance = FavoritePromptManager()
        return _fav_prompt_instance

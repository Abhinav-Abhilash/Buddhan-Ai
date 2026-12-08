"""
Stage 8 — Local-Only Two-Stage Acoustic Gate, MFCC Voiceprint, and Barge-In.

Audio is NEVER sent anywhere by this module: all RMS/ZCR gating and MFCC
extraction/comparison happen strictly locally using NumPy.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import numpy as np


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_VOICEPRINT_PATH = _PROJECT_ROOT / "DATA" / "voiceprint.npz"


def pcm16_to_float(pcm_bytes: bytes) -> np.ndarray:
    """Convert raw 16-bit signed little-endian PCM bytes to float32 numpy array."""
    if not pcm_bytes or len(pcm_bytes) < 2:
        return np.zeros(0, dtype=np.float32)
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    return np.frombuffer(pcm_bytes[:usable], dtype="<i2").astype(np.float32)


def compute_rms_and_zcr(pcm_bytes: bytes) -> Tuple[float, float]:
    """Compute root-mean-square amplitude (int16 scale) and zero-crossing rate."""
    sig = pcm16_to_float(pcm_bytes)
    if sig.size < 2:
        return 0.0, 0.0
    rms = float(np.sqrt(np.mean(sig * sig)))
    signs = np.signbit(sig)
    zcr = float(np.mean(signs[1:] != signs[:-1]))
    return rms, zcr


def passes_acoustic_wake_gate(
    pcm_bytes: bytes,
    sample_rate: int = 16000,
    min_rms: Optional[float] = None,
) -> Tuple[bool, str]:
    """
    Stage-1 local acoustic wake pre-gate BEFORE running speech recognition.

    Rejects silence, fan hum, short impulsive clicks, and ultrasonic noise
    using pure NumPy RMS/duration/ZCR checks (zero heavy models, zero network).
    """
    sig = pcm16_to_float(pcm_bytes)
    duration_s = sig.size / float(max(1, sample_rate))
    if duration_s < 0.15:
        return False, f"too_short ({duration_s:.2f}s)"

    thresh = float(min_rms if min_rms is not None else (os.getenv("BUDDHA_WAKE_MIN_RMS", "200.0") or 200.0))
    rms, zcr = compute_rms_and_zcr(pcm_bytes)
    if rms < thresh:
        return False, f"low_energy (rms={rms:.1f} < {thresh:.1f})"

    # Human speech zero-crossing rate sits comfortably inside [0.005, 0.48]
    if zcr < 0.003 or zcr > 0.52:
        return False, f"non_speech_zcr ({zcr:.3f})"

    return True, f"ok (rms={rms:.1f}, zcr={zcr:.3f}, dur={duration_s:.2f}s)"


# ── Pure-NumPy MFCC Extraction + Cosine / DTW Similarity ────────────────────

def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _mel_filterbank(sample_rate: int, n_fft: int, n_mels: int = 26) -> np.ndarray:
    low_mel = _hz_to_mel(np.array([80.0]))[0]
    high_mel = _hz_to_mel(np.array([sample_rate / 2.0]))[0]
    mel_points = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    bins = np.floor((n_fft + 1) * hz_points / sample_rate).astype(int)

    fbank = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        f_left, f_center, f_right = bins[m - 1], bins[m], bins[m + 1]
        if f_center > f_left:
            for k in range(f_left, f_center):
                if 0 <= k < fbank.shape[1]:
                    fbank[m - 1, k] = (k - f_left) / float(f_center - f_left)
        if f_right > f_center:
            for k in range(f_center, f_right):
                if 0 <= k < fbank.shape[1]:
                    fbank[m - 1, k] = (f_right - k) / float(f_right - f_center)
    return fbank


def extract_mfcc(
    pcm_bytes: bytes,
    sample_rate: int = 16000,
    n_mfcc: int = 13,
    n_mels: int = 26,
    n_fft: int = 512,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Extract MFCC frame matrix `(frames, n_mfcc)` and unit-normalized mean summary vector.
    Strictly local computation on PCM bytes.
    """
    sig = pcm16_to_float(pcm_bytes)
    if sig.size < n_fft:
        sig = np.pad(sig, (0, n_fft - sig.size))

    # Pre-emphasis filter
    sig = np.append(sig[0], sig[1:] - 0.97 * sig[:-1])

    frame_len = int(0.025 * sample_rate)
    hop_len = max(1, int(0.010 * sample_rate))
    num_frames = max(1, 1 + (sig.size - frame_len) // hop_len)

    pad_len = (num_frames - 1) * hop_len + frame_len
    if pad_len > sig.size:
        sig = np.pad(sig, (0, pad_len - sig.size))

    indices = (
        np.tile(np.arange(frame_len), (num_frames, 1))
        + np.tile(np.arange(0, num_frames * hop_len, hop_len), (frame_len, 1)).T
    )
    frames = sig[indices] * np.hamming(frame_len).astype(np.float32)

    mag = np.abs(np.fft.rfft(frames, n=n_fft))
    pow_frames = (1.0 / n_fft) * (mag ** 2)

    fb = _mel_filterbank(sample_rate, n_fft, n_mels=n_mels)
    mel_energies = np.dot(pow_frames, fb.T)
    mel_energies = np.where(mel_energies <= 1e-10, 1e-10, mel_energies)
    log_mel = np.log(mel_energies)

    # Orthogonal DCT-II matrix -> MFCCs 1..n_mfcc (dropping c0 energy offset)
    k = np.arange(1, n_mfcc + 1)[:, None]
    n = np.arange(n_mels)[None, :]
    dct_mat = np.sqrt(2.0 / n_mels) * np.cos(np.pi * k * (2.0 * n + 1.0) / (2.0 * n_mels))
    mfcc_frames = np.dot(log_mel, dct_mat.T).astype(np.float32)

    mean_vec = np.mean(mfcc_frames, axis=0)
    norm = float(np.linalg.norm(mean_vec))
    if norm > 1e-9:
        mean_vec = mean_vec / norm
    return mfcc_frames, mean_vec.astype(np.float32)


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-9 or nb < 1e-9:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _dtw_cosine_similarity(seq_a: np.ndarray, seq_b: np.ndarray, max_frames: int = 40) -> float:
    """Lightweight banded DTW similarity mapped to [0, 1] over downsampled MFCC sequences."""
    if seq_a.size == 0 or seq_b.size == 0:
        return 0.0
    # Downsample long recordings cleanly to keep CPU instant
    step_a = max(1, len(seq_a) // max_frames)
    step_b = max(1, len(seq_b) // max_frames)
    A = seq_a[::step_a][:max_frames]
    B = seq_b[::step_b][:max_frames]

    na = np.linalg.norm(A, axis=1, keepdims=True)
    nb = np.linalg.norm(B, axis=1, keepdims=True)
    A_n = A / np.where(na < 1e-9, 1.0, na)
    B_n = B / np.where(nb < 1e-9, 1.0, nb)

    cost = 1.0 - np.dot(A_n, B_n.T)  # cosine distance in [0, 2]
    n_len, m_len = cost.shape
    dp = np.full((n_len + 1, m_len + 1), np.inf, dtype=np.float32)
    dp[0, 0] = 0.0
    for i in range(1, n_len + 1):
        for j in range(1, m_len + 1):
            dp[i, j] = cost[i - 1, j - 1] + min(dp[i - 1, j], dp[i, j - 1], dp[i - 1, j - 1])
    avg_dist = float(dp[n_len, m_len] / float(n_len + m_len))
    return max(0.0, min(1.0, 1.0 - avg_dist))


class VoiceprintManager:
    """Manages local MFCC speaker enrollment and verification."""

    def __init__(self, npz_path: Optional[Path | str] = None):
        env_p = os.getenv("BUDDHA_VOICEPRINT_PATH", "").strip()
        self.npz_path = Path(npz_path) if npz_path else (Path(env_p) if env_p else _DEFAULT_VOICEPRINT_PATH)
        self._lock = threading.RLock()
        self._runtime_enabled: Optional[bool] = None
        self._vectors: Optional[np.ndarray] = None
        self._sequences: List[np.ndarray] = []
        self._load()

    def _load(self) -> None:
        with self._lock:
            self._vectors = None
            self._sequences = []
            if not self.npz_path.exists():
                return
            try:
                data = np.load(str(self.npz_path), allow_pickle=False)
                if "vectors" in data:
                    self._vectors = np.array(data["vectors"], dtype=np.float32)
                cnt = int(data["seq_count"]) if "seq_count" in data else 0
                for idx in range(cnt):
                    k = f"seq_{idx}"
                    if k in data:
                        self._sequences.append(np.array(data[k], dtype=np.float32))
            except Exception as exc:
                print(f"[Voiceprint] Failed loading {self.npz_path}: {exc}")

    def is_enrolled(self) -> bool:
        with self._lock:
            return self._vectors is not None and len(self._vectors) > 0

    def is_enabled(self) -> bool:
        with self._lock:
            if self._runtime_enabled is not None:
                return self._runtime_enabled
            return os.getenv("BUDDHA_VOICEPRINT_ENABLED", "0").strip().lower() in ("1", "true", "yes")

    def set_enabled(self, enabled: bool) -> str:
        with self._lock:
            if enabled and not self.is_enrolled():
                return "Cannot enable voiceprint verification before enrolling. Say 'enroll my voice' first."
            self._runtime_enabled = bool(enabled)
        return "Voiceprint speaker verification enabled." if enabled else "Voiceprint speaker verification disabled."

    def enroll_from_samples(
        self,
        samples: Sequence[bytes],
        sample_rate: int = 16000,
    ) -> Tuple[bool, str]:
        """Extract local MFCC templates from 5 (or >=3) PCM samples and save to DATA/voiceprint.npz."""
        if len(samples) < 3:
            return False, f"Need at least 3 voice samples to enroll (got {len(samples)})."

        vectors: List[np.ndarray] = []
        seqs: List[np.ndarray] = []
        for s in samples:
            if not s or len(s) < 640:
                continue
            frames, vec = extract_mfcc(s, sample_rate=sample_rate)
            vectors.append(vec)
            seqs.append(frames)

        if len(vectors) < 3:
            return False, "Recorded audio samples were too quiet or short. Please try again."

        self.npz_path.parent.mkdir(parents=True, exist_ok=True)
        mat = np.stack(vectors, axis=0).astype(np.float32)
        save_dict = {"vectors": mat, "seq_count": np.array(len(seqs), dtype=np.int32)}
        for idx, seq in enumerate(seqs):
            save_dict[f"seq_{idx}"] = seq.astype(np.float32)

        with self._lock:
            np.savez(str(self.npz_path), **save_dict)
            self._vectors = mat
            self._sequences = seqs

        return True, f"Enrolled voiceprint locally with {len(vectors)} MFCC samples at {self.npz_path.name}."

    def enroll_interactive(self, num_samples: int = 5) -> Tuple[bool, str]:
        """Record 5 spoken samples locally using the microphone and enroll."""
        try:
            import speech_recognition as sr
        except Exception as exc:
            return False, f"SpeechRecognition unavailable for voice enrollment: {exc}"

        rec = sr.Recognizer()
        samples: List[bytes] = []
        try:
            with sr.Microphone(sample_rate=16000) as source:
                rec.adjust_for_ambient_noise(source, duration=0.4)
                for i in range(1, num_samples + 1):
                    print(f"[Voiceprint] Sample {i}/{num_samples} - say 'Hey Buddha'...")
                    audio = rec.listen(source, timeout=8, phrase_time_limit=4)
                    samples.append(audio.get_raw_data(convert_rate=16000, convert_width=2))
        except Exception as exc:
            return False, f"Microphone enrollment interrupted: {exc}"

        return self.enroll_from_samples(samples, sample_rate=16000)

    def verify_audio(
        self,
        pcm_bytes: bytes,
        sample_rate: int = 16000,
        threshold: Optional[float] = None,
    ) -> Tuple[bool, float]:
        """Compare spoken PCM audio locally against enrolled MFCC templates."""
        with self._lock:
            if self._vectors is None or len(self._vectors) == 0:
                return True, 1.0  # Not enrolled yet -> pass unless explicitly missing
            vectors = self._vectors
            seqs = list(self._sequences)

        thresh = float(threshold if threshold is not None else (os.getenv("BUDDHA_VOICEPRINT_THRESHOLD", "0.72") or 0.72))
        frames, vec = extract_mfcc(pcm_bytes, sample_rate=sample_rate)

        cos_scores = [_cosine_similarity(vec, tpl) for tpl in vectors]
        best_cos = max(cos_scores) if cos_scores else 0.0

        dtw_scores = [_dtw_cosine_similarity(frames, s) for s in seqs[:5]]
        best_dtw = max(dtw_scores) if dtw_scores else best_cos

        blended = 0.65 * best_cos + 0.35 * best_dtw
        return blended >= thresh, round(float(blended), 4)


# ── Optional Barge-In Support (off by default: BUDDHA_BARGE_IN=0) ───────────

def is_barge_in_enabled() -> bool:
    return os.getenv("BUDDHA_BARGE_IN", "0").strip().lower() in ("1", "true", "yes")


def should_trigger_barge_in(pcm_bytes: bytes, min_rms: Optional[float] = None) -> bool:
    """Return True if spoken energy clears the barge-in threshold (headphone-friendly)."""
    thresh = float(min_rms if min_rms is not None else (os.getenv("BUDDHA_BARGE_IN_RMS", "900.0") or 900.0))
    rms, zcr = compute_rms_and_zcr(pcm_bytes)
    return rms >= thresh and (0.004 <= zcr <= 0.48)


_voiceprint_mgr: Optional[VoiceprintManager] = None
_vp_lock = threading.Lock()


def get_voiceprint_manager() -> VoiceprintManager:
    global _voiceprint_mgr
    with _vp_lock:
        if _voiceprint_mgr is None:
            _voiceprint_mgr = VoiceprintManager()
        return _voiceprint_mgr

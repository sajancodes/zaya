"""Speaker Voiceprint Biometrics & Acoustic Verification Guard for Zaya.
Created and developed by Sajan Rai.

Extracts acoustic features (pitch via normalized autocorrelation, zero-crossing rate,
spectral centroid, spectral roll-off, energy envelope) from 16-bit mono PCM audio
to verify speaker identity and guard voice-activated operations.
"""
from __future__ import annotations

import json
import logging
import math
import struct
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Tuple

from core.runtime_paths import mutable_path

logger = logging.getLogger(__name__)

_PROFILE_PATH = mutable_path(Path(__file__).resolve().parent.parent / "memory" / "voiceprint_profile.json")


@dataclass
class AcousticFeatures:
    pitch_hz: float
    spectral_centroid_hz: float
    zero_crossing_rate: float
    energy_rms: float
    spectral_rolloff_hz: float
    mfcc_embedding: List[float] = field(default_factory=list)


@dataclass
class VerificationResult:
    match: bool
    confidence: float
    distance: float
    metrics: dict[str, Any]
    enrolled: bool


def compute_mfcc(
    samples: List[float],
    sample_rate: int = 16000,
    n_mfcc: int = 13,
    n_mels: int = 26,
    n_fft: int = 512,
    hop_length: int = 160,
) -> List[float]:
    """Extract 12 normalized mean MFCC coefficients (C1-C12) from audio samples using NumPy."""
    try:
        import numpy as np
        arr = np.asarray(samples, dtype=np.float32)
        if len(arr) < n_fft:
            return []

        num_frames = 1 + (len(arr) - n_fft) // hop_length
        if num_frames <= 0:
            return []

        frames = np.lib.stride_tricks.sliding_window_view(
            arr[: (num_frames - 1) * hop_length + n_fft], n_fft
        )[::hop_length]
        windowed = frames * np.hanning(n_fft)
        spec = np.abs(np.fft.rfft(windowed, n=n_fft)) ** 2

        low_freq_mel = 80.0
        high_freq_mel = 2595 * np.log10(1 + (sample_rate / 2) / 700)
        mel_points = np.linspace(low_freq_mel, high_freq_mel, n_mels + 2)
        hz_points = 700 * (10 ** (mel_points / 2595) - 1)
        bin_points = np.floor((n_fft + 1) * hz_points / sample_rate).astype(int)
        bin_points = np.clip(bin_points, 0, n_fft // 2)

        fbank = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
        for m in range(1, n_mels + 1):
            f_m_minus = bin_points[m - 1]
            f_m = bin_points[m]
            f_m_plus = bin_points[m + 1]
            for k in range(f_m_minus, f_m):
                fbank[m - 1, k] = (k - bin_points[m - 1]) / max(bin_points[m] - bin_points[m - 1], 1e-6)
            for k in range(f_m, f_m_plus):
                fbank[m - 1, k] = (bin_points[m + 1] - k) / max(bin_points[m + 1] - bin_points[m], 1e-6)

        filter_banks = np.dot(spec, fbank.T)
        filter_banks = np.where(filter_banks <= 0, 1e-9, filter_banks)
        log_mel = np.log(filter_banks)

        N = n_mels
        k = np.arange(n_mfcc)
        n = np.arange(N)
        dct_matrix = np.cos(np.pi * (n + 0.5)[:, None] * k[None, :] / N) * np.sqrt(2.0 / N)
        mfcc = np.dot(log_mel, dct_matrix)

        m = np.mean(mfcc[:, 1:], axis=0)
        norm = np.linalg.norm(m) + 1e-9
        norm_m = m / norm
        return [round(float(x), 4) for x in norm_m]
    except Exception as exc:
        logger.debug("MFCC computation failed: %s", exc)
        return []


def _cosine_similarity(v1: List[float], v2: List[float]) -> float:
    """Compute cosine similarity between two float vectors."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot = sum(a * b for a, b in zip(v1, v2))
    norm1 = math.sqrt(sum(a * a for a in v1))
    norm2 = math.sqrt(sum(b * b for b in v2))
    if norm1 < 1e-9 or norm2 < 1e-9:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm1 * norm2)))


def _extract_pcm_samples(pcm_bytes: bytes) -> List[float]:
    """Convert 16-bit signed little-endian PCM bytes into normalized floats (-1.0 to 1.0)."""
    count = len(pcm_bytes) // 2
    if count == 0:
        return []
    raw = struct.unpack(f"<{count}h", pcm_bytes[:count * 2])
    return [s / 32768.0 for s in raw]


def extract_features(pcm_bytes: bytes, sample_rate: int = 16000) -> Optional[AcousticFeatures]:
    """Extract acoustic voiceprint features from raw PCM audio."""
    samples = _extract_pcm_samples(pcm_bytes)
    if len(samples) < 512:
        return None

    # 1. Energy RMS
    energy_rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    if energy_rms < 0.005:
        # Too quiet / pure silence
        return None

    # 2. Zero Crossing Rate (ZCR)
    zero_crossings = sum(
        1 for i in range(1, len(samples))
        if (samples[i] >= 0 and samples[i - 1] < 0) or (samples[i] < 0 and samples[i - 1] >= 0)
    )
    zcr = zero_crossings / float(len(samples))

    # 3. Fundamental frequency (pitch) via normalized autocorrelation
    # Human speech pitch typically lies between 70 Hz and 400 Hz
    min_lag = int(sample_rate / 400)
    max_lag = int(sample_rate / 70)
    max_lag = min(max_lag, len(samples) // 2)

    best_pitch_hz = 0.0
    best_corr = 0.0
    n = len(samples) // 2

    # Downsampled fast autocorrelation
    step = 2
    for lag in range(min_lag, max_lag, step):
        num = sum(samples[i] * samples[i + lag] for i in range(0, n, step))
        denom1 = sum(samples[i] ** 2 for i in range(0, n, step))
        denom2 = sum(samples[i + lag] ** 2 for i in range(0, n, step))
        norm_denom = math.sqrt(denom1 * denom2)
        if norm_denom > 1e-9:
            corr = num / norm_denom
            if corr > best_corr and corr > 0.35:
                best_corr = corr
                best_pitch_hz = sample_rate / float(lag)

    # 4. Spectral Centroid & Spectral Roll-off (approximate discrete frequency bins)
    # Using windowed DFT magnitude estimation across 64 log-spaced filterbanks
    num_bins = 64
    bin_freqs = [80.0 * ((sample_rate / 2.0 / 80.0) ** (b / float(num_bins - 1))) for b in range(num_bins)]
    magnitudes = [0.0] * num_bins

    # Short FFT or Goertzel / discrete transform approximation
    t_vals = [i / float(sample_rate) for i in range(min(len(samples), 1024))]
    sub_samples = samples[:len(t_vals)]

    for b, freq in enumerate(bin_freqs):
        omega = 2.0 * math.pi * freq
        # Fast inner product with cosine and sine basis
        re_sum = sum(s * math.cos(omega * t) for s, t in zip(sub_samples, t_vals))
        im_sum = sum(s * math.sin(omega * t) for s, t in zip(sub_samples, t_vals))
        magnitudes[b] = math.sqrt(re_sum * re_sum + im_sum * im_sum)

    total_mag = sum(magnitudes)
    if total_mag > 1e-9:
        spectral_centroid = sum(f * m for f, m in zip(bin_freqs, magnitudes)) / total_mag

        # Spectral roll-off: frequency below which 85% of magnitude lies
        cum_threshold = total_mag * 0.85
        cum_sum = 0.0
        spectral_rolloff = bin_freqs[-1]
        for f, m in zip(bin_freqs, magnitudes):
            cum_sum += m
            if cum_sum >= cum_threshold:
                spectral_rolloff = f
                break
    else:
        spectral_centroid = 1000.0
        spectral_rolloff = 2500.0

    # 5. Extract 12-dim normalized MFCC acoustic vector
    mfcc_embedding = compute_mfcc(samples, sample_rate=sample_rate)

    return AcousticFeatures(
        pitch_hz=round(best_pitch_hz, 1),
        spectral_centroid_hz=round(spectral_centroid, 1),
        zero_crossing_rate=round(zcr, 4),
        energy_rms=round(energy_rms, 4),
        spectral_rolloff_hz=round(spectral_rolloff, 1),
        mfcc_embedding=mfcc_embedding,
    )


class VoiceprintManager:
    """Manages enrollment and biometric speaker verification."""

    def __init__(self, profile_path: Optional[Path] = None) -> None:
        self.path = profile_path or _PROFILE_PATH
        self._lock = threading.RLock()
        self._profile: dict[str, Any] = self._load_profile()

    def _load_profile(self) -> dict[str, Any]:
        with self._lock:
            if self.path.exists():
                try:
                    return json.loads(self.path.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed to load voiceprint profile: %s", exc)
            return {"enrolled": False, "samples_count": 0, "features": {}}

    def _save_profile(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._profile, indent=2), encoding="utf-8")

    def enroll(self, pcm_bytes: bytes, sample_rate: int = 16000, owner_name: str = "Sajan Rai") -> Tuple[bool, str]:
        """Enroll an audio sample to build or refine the owner's acoustic voiceprint."""
        feat = extract_features(pcm_bytes, sample_rate)
        if not feat:
            return False, "Audio sample too quiet, too short, or lacks recognizable speech."

        with self._lock:
            count = self._profile.get("samples_count", 0)
            existing = self._profile.get("features", {})
            self._profile["owner_name"] = owner_name or self._profile.get("owner_name", "Sajan Rai")

            # Exponential moving average for profile adaptation
            feat_dict = asdict(feat)
            if count == 0:
                self._profile["features"] = feat_dict
                self._profile["samples_count"] = 1
                self._profile["enrolled"] = True
            else:
                alpha = 1.0 / min(count + 1, 10)
                for k, v in feat_dict.items():
                    cur = existing.get(k, v)
                    if isinstance(v, list):
                        if not cur or len(cur) != len(v):
                            existing[k] = list(v)
                        else:
                            existing[k] = [round((1.0 - alpha) * c + alpha * item, 4) for c, item in zip(cur, v)]
                    elif isinstance(v, (int, float)):
                        existing[k] = round((1.0 - alpha) * cur + alpha * v, 4)
                    else:
                        existing[k] = v
                self._profile["samples_count"] = count + 1
                self._profile["enrolled"] = True

            self._save_profile()
            return True, f"Voice sample enrolled (total samples: {self._profile['samples_count']})."

    def verify(
        self,
        pcm_bytes: bytes,
        sample_rate: int = 16000,
        threshold: float = 0.55,
        check_liveness: bool = False,
    ) -> VerificationResult:
        """Verify if an audio sample matches the enrolled owner voiceprint."""
        with self._lock:
            if not self._profile.get("enrolled", False):
                # When not enrolled, permissive mode with notice
                return VerificationResult(
                    match=True,
                    confidence=1.0,
                    distance=0.0,
                    metrics={"notice": "Speaker voiceprint not yet enrolled; permissive default."},
                    enrolled=False,
                )

            feat = extract_features(pcm_bytes, sample_rate)
            if not feat:
                return VerificationResult(
                    match=False,
                    confidence=0.0,
                    distance=1.0,
                    metrics={"error": "Audio sample has insufficient speech signal."},
                    enrolled=True,
                )

            target = self._profile.get("features", {})

            # Minimum energy check to reject faint room noises, whispering, or distant TV
            if feat.energy_rms < 0.008:
                return VerificationResult(
                    match=False,
                    confidence=0.0,
                    distance=1.0,
                    metrics={"error": "Audio energy too low; likely background noise."},
                    enrolled=True,
                )

            # 1. Pitch distance (weight 0.28 when MFCC present, 0.45 otherwise)
            t_pitch = target.get("pitch_hz", 150.0)
            if t_pitch > 0 and feat.pitch_hz > 0:
                p_err_base = abs(feat.pitch_hz - t_pitch) / t_pitch
                # Allow subharmonic halving/doubling artifact only within a tight 6% window
                if abs(feat.pitch_hz * 2.0 - t_pitch) / t_pitch < 0.06:
                    p_err = abs(feat.pitch_hz * 2.0 - t_pitch) / t_pitch
                elif abs(feat.pitch_hz / 2.0 - t_pitch) / t_pitch < 0.06:
                    p_err = abs(feat.pitch_hz / 2.0 - t_pitch) / t_pitch
                else:
                    p_err = p_err_base

                if p_err > 0.16:
                    # Steep non-linear penalty for mismatched voice pitch
                    p_dist = min(2.0, (p_err / 0.16) ** 1.8 * 0.40)
                else:
                    p_dist = p_err
            else:
                p_dist = 0.50

            # 2. Centroid distance
            t_centroid = target.get("spectral_centroid_hz", 1200.0)
            c_dist = abs(feat.spectral_centroid_hz - t_centroid) / max(t_centroid, 100.0)

            # 3. ZCR distance
            t_zcr = target.get("zero_crossing_rate", 0.05)
            z_dist = abs(feat.zero_crossing_rate - t_zcr) / max(t_zcr, 0.01)

            # 4. MFCC distance (weight 0.60 when present)
            target_mfcc = target.get("mfcc_embedding", [])
            has_mfcc = bool(target_mfcc and feat.mfcc_embedding and len(target_mfcc) == len(feat.mfcc_embedding))
            if has_mfcc:
                mfcc_sim = _cosine_similarity(feat.mfcc_embedding, target_mfcc)
                if mfcc_sim >= 0.82:
                    mfcc_dist = max(0.0, 1.0 - mfcc_sim)
                else:
                    # Steep non-linear penalty when vocal tract resonance does not match
                    mfcc_dist = min(2.0, (1.0 - mfcc_sim) * 2.2)

                weighted_dist = (0.60 * min(mfcc_dist, 2.0)) + (0.28 * min(p_dist, 2.0)) + (0.08 * min(c_dist, 2.0)) + (0.04 * min(z_dist, 2.0))
            else:
                weighted_dist = (0.45 * min(p_dist, 2.0)) + (0.35 * min(c_dist, 2.0)) + (0.20 * min(z_dist, 2.0))
                mfcc_sim = max(0.0, 1.0 - weighted_dist)

            # 5. Optional physical acoustic liveness check
            liveness_ok = True
            liveness_score = 1.0
            if check_liveness:
                try:
                    from core.voice_antispoof import VoiceAntiSpoofEngine
                    live_res = VoiceAntiSpoofEngine(sample_rate=sample_rate).evaluate_pcm(pcm_bytes)
                    liveness_ok = live_res.is_live
                    liveness_score = live_res.liveness_score
                    if not liveness_ok:
                        weighted_dist += 0.40
                except Exception:
                    pass

            confidence = max(0.0, min(1.0, 1.0 - (weighted_dist / 1.5)))
            is_match = (weighted_dist <= threshold) and liveness_ok

            return VerificationResult(
                match=is_match,
                confidence=round(confidence, 3),
                distance=round(weighted_dist, 3),
                metrics={
                    "sample_features": asdict(feat),
                    "target_features": target,
                    "weighted_distance": round(weighted_dist, 3),
                    "mfcc_similarity": round(mfcc_sim, 3) if has_mfcc else None,
                    "liveness_score": round(liveness_score, 3) if check_liveness else None,
                },
                enrolled=True,
            )

    def enroll_from_microphone(
        self,
        duration_sec: float = 4.0,
        sample_rate: int = 16000,
        progress_callback: Optional[Any] = None,
        device: Optional[Any] = None,
    ) -> Tuple[bool, str]:
        """Record directly from microphone and enroll owner voiceprint."""
        try:
            import time
            import sounddevice as sd
            import numpy as np

            recorded: List[np.ndarray] = []

            def _cb(indata, _frames, _time, _status):
                recorded.append(indata.copy())

            if progress_callback:
                progress_callback(0.0, "Listening... speak naturally to calibrate your voice.")

            stream = sd.InputStream(
                samplerate=sample_rate,
                channels=1,
                dtype="int16",
                blocksize=1024,
                device=device,
                callback=_cb,
            )
            with stream:
                steps = 10
                for step in range(steps):
                    time.sleep(duration_sec / steps)
                    if progress_callback:
                        progress = (step + 1) / steps
                        rem = duration_sec * (1.0 - progress)
                        progress_callback(progress, f"Recording... {rem:.1f}s remaining")

            if not recorded:
                return False, "No audio captured from microphone."

            audio_data = np.concatenate(recorded, axis=0)
            pcm_bytes = audio_data.tobytes()
            return self.enroll(pcm_bytes, sample_rate=sample_rate)
        except Exception as exc:
            return False, f"Microphone enrollment failed: {exc}"

    def reset(self) -> None:
        """Reset owner voiceprint enrollment."""
        with self._lock:
            self._profile = {"enrolled": False, "samples_count": 0, "features": {}}
            self._save_profile()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enrolled": self._profile.get("enrolled", False),
                "samples_count": self._profile.get("samples_count", 0),
                "features": self._profile.get("features", {}),
            }


_voiceprint_mgr: Optional[VoiceprintManager] = None
_vp_lock = threading.Lock()
_recent_audio_provider: Optional[Any] = None


def set_recent_audio_provider(fn: Any) -> None:
    global _recent_audio_provider
    _recent_audio_provider = fn


def get_recent_audio() -> bytes:
    if _recent_audio_provider is not None:
        try:
            return _recent_audio_provider() or b""
        except Exception:
            pass
    return b""


def get_voiceprint_manager() -> VoiceprintManager:
    global _voiceprint_mgr
    with _vp_lock:
        if _voiceprint_mgr is None:
            _voiceprint_mgr = VoiceprintManager()
        return _voiceprint_mgr

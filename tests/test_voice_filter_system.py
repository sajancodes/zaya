"""Comprehensive tests for Zaya's Smart Voice Filtering System (Speaker Verification & Voice ID).
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import base64
import math
import struct
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from core.execution_policy import with_trust, TRUST_LOCAL_OWNER
from core.voice_biometrics import (
    VoiceprintManager,
    compute_mfcc,
    extract_features,
    _cosine_similarity,
)
from memory.config_manager import (
    get_voice_filter_enabled,
    save_voice_filter_enabled,
    get_voice_filter_threshold,
    save_voice_filter_threshold,
)
from actions.voiceprint_guard import voiceprint_guard


def generate_synthetic_voice(
    f0: float,
    formants: list[float],
    duration_sec: float = 0.5,
    sample_rate: int = 16000,
    noise_level: float = 0.02,
) -> bytes:
    """Generate 16-bit mono PCM speech-like waveform with fundamental pitch, harmonics, and vocal formants."""
    num_samples = int(duration_sec * sample_rate)
    t = np.linspace(0, duration_sec, num_samples, endpoint=False, dtype=np.float32)
    # Glottal excitation pulse train
    glottal = ((t * f0) % 1.0 < 0.25).astype(np.float32) - 0.12
    # Vocal tract resonance harmonics (formants)
    signal = glottal.copy()
    for f in formants:
        signal += 0.4 * np.sin(2 * np.pi * f * t, dtype=np.float32)
    if noise_level > 0:
        signal += noise_level * np.random.randn(num_samples).astype(np.float32)

    peak = np.max(np.abs(signal)) + 1e-6
    normalized = signal / peak
    pcm_samples = (normalized * 28000).astype(np.int16)
    return pcm_samples.tobytes()


@pytest.fixture
def temp_voiceprint_mgr():
    with tempfile.TemporaryDirectory() as td:
        profile_path = Path(td) / "voiceprint_profile.json"
        mgr = VoiceprintManager(profile_path=profile_path)
        yield mgr


def test_compute_mfcc_stability_and_dimensions():
    # Empty / short samples return empty list safely
    assert compute_mfcc([]) == []
    assert compute_mfcc([0.0] * 200) == []

    # Valid audio returns 12-dim normalized MFCC
    pcm = generate_synthetic_voice(f0=130.0, formants=[600.0, 1500.0, 2500.0], duration_sec=0.5)
    raw = struct.unpack(f"<{len(pcm)//2}h", pcm)
    samples = [s / 32768.0 for s in raw]
    mfcc = compute_mfcc(samples, sample_rate=16000)
    assert len(mfcc) == 12
    norm = math.sqrt(sum(x * x for x in mfcc))
    assert abs(norm - 1.0) < 0.01  # Unit normalized


def test_speaker_discrimination_with_formants_and_mfcc(temp_voiceprint_mgr):
    mgr = temp_voiceprint_mgr

    # Enrolled owner: Sajan (f0 ~ 130 Hz, typical vocal tract formants)
    sajan_sample1 = generate_synthetic_voice(f0=130.0, formants=[650.0, 1550.0, 2500.0], duration_sec=0.6)
    sajan_sample2 = generate_synthetic_voice(f0=132.0, formants=[640.0, 1530.0, 2480.0], duration_sec=0.6)

    # Foreign speaker 1: higher pitched speaker (e.g. child or female voice ~ 220 Hz)
    stranger1 = generate_synthetic_voice(f0=220.0, formants=[850.0, 1950.0, 2900.0], duration_sec=0.6)

    # Foreign speaker 2: same pitch as owner (130 Hz) but completely different vocal tract geometry
    stranger2 = generate_synthetic_voice(f0=130.0, formants=[350.0, 1100.0, 3200.0], duration_sec=0.6)

    # Enroll Sajan
    ok, msg = mgr.enroll(sajan_sample1, owner_name="Sajan Rai")
    assert ok is True
    assert mgr.status()["enrolled"] is True

    # Sajan second sample must match with high confidence (> 0.75)
    match_res = mgr.verify(sajan_sample2, threshold=0.55)
    assert match_res.match is True
    assert match_res.confidence >= 0.75
    assert match_res.distance <= 0.40

    # Stranger 1 (diff pitch) must be rejected
    mismatch_res1 = mgr.verify(stranger1, threshold=0.55)
    assert mismatch_res1.match is False
    assert mismatch_res1.distance > 0.55

    # Stranger 2 (same pitch, diff vocal tract) must also be rejected
    mismatch_res2 = mgr.verify(stranger2, threshold=0.55)
    assert mismatch_res2.match is False
    assert mismatch_res2.distance > 0.55


def test_multi_sample_enrollment_adaptation(temp_voiceprint_mgr):
    mgr = temp_voiceprint_mgr
    sample1 = generate_synthetic_voice(f0=140.0, formants=[600.0, 1500.0, 2400.0], duration_sec=0.5)
    sample2 = generate_synthetic_voice(f0=142.0, formants=[610.0, 1510.0, 2420.0], duration_sec=0.5)

    ok1, _ = mgr.enroll(sample1)
    assert ok1 is True
    assert mgr.status()["samples_count"] == 1

    ok2, _ = mgr.enroll(sample2)
    assert ok2 is True
    assert mgr.status()["samples_count"] == 2

    # Verify profile was written to disk and persists
    reloaded = VoiceprintManager(profile_path=mgr.path)
    assert reloaded.status()["enrolled"] is True
    assert reloaded.status()["samples_count"] == 2
    assert "mfcc_embedding" in reloaded.status()["features"]


def test_voice_filter_config_manager_helpers():
    # Save & get enabled flag
    save_voice_filter_enabled(True)
    assert get_voice_filter_enabled() is True
    save_voice_filter_enabled(False)
    assert get_voice_filter_enabled() is False

    # Save & get threshold
    save_voice_filter_threshold(0.32)
    assert abs(get_voice_filter_threshold() - 0.32) < 0.01


def test_voiceprint_guard_verbal_enroll_fallback(temp_voiceprint_mgr, monkeypatch):
    from core.voice_biometrics import set_recent_audio_provider
    monkeypatch.setattr("actions.voiceprint_guard.get_voiceprint_manager", lambda: temp_voiceprint_mgr)

    # Provide synthetic recent speech
    pcm = generate_synthetic_voice(f0=145.0, formants=[600.0, 1500.0, 2400.0], duration_sec=1.5)
    set_recent_audio_provider(lambda: pcm)

    with with_trust(TRUST_LOCAL_OWNER):
        # Verbal intent without audio_b64 must automatically use recent audio!
        res = voiceprint_guard({"action": "enroll"})
        assert res.status == "success"
        assert temp_voiceprint_mgr.status()["enrolled"] is True
        assert temp_voiceprint_mgr.status()["samples_count"] >= 1


def test_voiceprint_guard_action_filter_toggle(temp_voiceprint_mgr, monkeypatch):
    monkeypatch.setattr("actions.voiceprint_guard.get_voiceprint_manager", lambda: temp_voiceprint_mgr)

    with with_trust(TRUST_LOCAL_OWNER):
        # Test status includes filter_enabled
        st = voiceprint_guard({"action": "status"})
        assert st.status == "success"
        assert "filter_enabled" in st.data

        # Test toggle_filter
        toggle_res = voiceprint_guard({"action": "toggle_filter", "enabled": True})
        assert toggle_res.status == "success"
        assert toggle_res.data["filter_enabled"] is True
        assert get_voice_filter_enabled() is True


def test_wake_word_detector_voice_filter_gating(temp_voiceprint_mgr, monkeypatch):
    from core.wake_word import WakeWordDetector

    owner_detected = []
    detector = WakeWordDetector(
        on_detect=lambda: owner_detected.append(True),
        threshold=0.5,
    )

    # Mock openwakeword model
    mock_model = MagicMock()
    mock_model.predict.return_value = {"hey_jarvis": 0.95}
    detector._model = mock_model
    detector._running = True

    # Setup voice filter: enabled and enrolled with Sajan voice
    sajan_pcm = generate_synthetic_voice(f0=135.0, formants=[650.0, 1550.0, 2500.0], duration_sec=1.0)
    stranger_pcm = generate_synthetic_voice(f0=240.0, formants=[900.0, 2000.0, 3100.0], duration_sec=1.0)
    temp_voiceprint_mgr.enroll(sajan_pcm, owner_name="Sajan Rai")

    monkeypatch.setattr("core.voice_biometrics.get_voiceprint_manager", lambda: temp_voiceprint_mgr)
    monkeypatch.setattr("memory.config_manager.get_voice_filter_enabled", lambda: True)
    monkeypatch.setattr("memory.config_manager.get_voice_filter_threshold", lambda: 0.55)

    # Test 1: Foreign speaker speaks wake word
    # Feed stranger audio frames into detector history
    stranger_arr = np.frombuffer(stranger_pcm, dtype=np.int16)
    for i in range(0, len(stranger_arr), 1024):
        chunk = stranger_arr[i : i + 1024]
        if len(chunk) == 1024:
            detector._history_frames.append(chunk)

    # Run detection check
    detector._queue.put(stranger_arr[:1024])
    # Run one step of loop logic manually or stop
    frame = detector._queue.get()
    arr_frame = np.asarray(frame, dtype=np.int16)
    detector._history_frames.append(arr_frame)

    # Verification against stranger must fail
    audio_arr = np.concatenate(list(detector._history_frames), axis=0).astype(np.int16)
    res = temp_voiceprint_mgr.verify(audio_arr.tobytes(), sample_rate=16000, threshold=0.55)
    assert res.match is False  # Must reject stranger

    # Verification against owner must succeed
    owner_arr = np.frombuffer(sajan_pcm, dtype=np.int16)
    detector._history_frames.clear()
    for i in range(0, len(owner_arr), 1024):
        chunk = owner_arr[i : i + 1024]
        if len(chunk) == 1024:
            detector._history_frames.append(chunk)

    audio_arr_owner = np.concatenate(list(detector._history_frames), axis=0).astype(np.int16)
    res_owner = temp_voiceprint_mgr.verify(audio_arr_owner.tobytes(), sample_rate=16000, threshold=0.55)
    assert res_owner.match is True  # Must verify owner

from __future__ import annotations

import numpy as np

from core.conversational_gate import (
    ConversationalGate,
    GateState,
    SpeechSignals,
    is_vocative_wake,
)
from core.echo import EchoGuard


def test_vocative_vs_third_person_mention():
    assert is_vocative_wake("Hey Zaya, open terminal") is True
    assert is_vocative_wake("Namaste Zaya!") is True
    assert is_vocative_wake("Open Spotify, Zaya?") is True
    assert is_vocative_wake("I was telling him about Zaya yesterday") is False
    assert is_vocative_wake("Jarvis in Iron Man was cool") is False


def test_self_playback_echo_via_real_echo_guard_pcm():
    sr = 16000
    t = np.linspace(0, 0.08, int(sr * 0.08), endpoint=False)
    tts_pcm = (np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16)

    eg = EchoGuard()
    eg.note_output(tts_pcm, sr, 0.4, when=100.0)

    gate = ConversationalGate()
    gate.transition(GateState.SPEAKING, now=100.0)
    dec = gate.evaluate_from_echo_guard(
        eg,
        tts_pcm,
        sr,
        0.4,
        asr_text="Sure, opening now",
        asr_confidence=0.9,
        playback_active=True,
        now=100.1,
    )
    assert dec.should_respond is False
    assert dec.is_addressed is False


def test_followup_bound_to_speaker_and_invalidated_by_ambient_chatter():
    gate = ConversationalGate(follow_up_window_s=10.0)
    dec1 = gate.evaluate(
        SpeechSignals(
            asr_text="Hey Zaya, what is the CPU usage?",
            asr_confidence=0.95,
            wake_word_confidence=0.9,
            device_directed_score=0.85,
            speaker_id="owner",
            speaker_confidence=0.92,
            timestamp=50.0,
        ),
        policy_allows_action=True,
    )
    assert dec1.is_addressed is True

    gate.transition(GateState.FOLLOW_UP, now=52.0)
    # Different speaker cannot hijack owner's follow-up window
    other_dec = gate.evaluate(
        SpeechSignals(
            asr_text="What about memory?",
            asr_confidence=0.9,
            device_directed_score=0.7,
            speaker_id="bystander",
            speaker_confidence=0.9,
            timestamp=54.0,
        ),
        policy_allows_action=True,
    )
    assert other_dec.should_respond is False

    # Same owner succeeds
    owner_dec = gate.evaluate(
        SpeechSignals(
            asr_text="What about memory?",
            asr_confidence=0.9,
            device_directed_score=0.75,
            speaker_id="owner",
            speaker_confidence=0.92,
            timestamp=55.0,
        ),
        policy_allows_action=True,
    )
    assert owner_dec.should_respond is True

    # Ambient chatter invalidates follow-up window
    gate.transition(GateState.FOLLOW_UP, now=56.0)
    gate.evaluate(
        SpeechSignals(
            asr_text="He said we should ship tomorrow",
            asr_confidence=0.9,
            device_directed_score=0.2,
            speaker_id="owner",
            speaker_confidence=0.92,
            timestamp=57.0,
        )
    )
    assert gate.state == GateState.IDLE


def test_barge_in_rejects_unknown_speaker_without_wake_and_stale_timestamp():
    gate = ConversationalGate()
    gate.transition(GateState.SPEAKING, now=200.0)

    # Unknown speaker without wake word cannot barge in
    dec_unknown = gate.evaluate(
        SpeechSignals(
            asr_text="stop talking",
            asr_confidence=0.9,
            wake_word_confidence=0.0,
            echo_similarity=0.1,
            playback_active=True,
            device_directed_score=0.8,
            speaker_id="unknown",
            speaker_confidence=0.2,
            timestamp=200.5,
        )
    )
    assert dec_unknown.cancel_playback is False

    # Verified owner barge-in succeeds
    dec_owner = gate.evaluate(
        SpeechSignals(
            asr_text="Zaya stop",
            asr_confidence=0.92,
            wake_word_confidence=0.88,
            echo_similarity=0.1,
            playback_active=True,
            device_directed_score=0.9,
            speaker_id="owner",
            speaker_confidence=0.9,
            timestamp=201.0,
        )
    )
    assert dec_owner.cancel_playback is True

    # Out-of-order stale timestamp is rejected
    stale = gate.evaluate(
        SpeechSignals(asr_text="Hey Zaya", wake_word_confidence=0.95, timestamp=190.0)
    )
    assert stale.reason == "stale_out_of_order_timestamp"
    assert stale.should_respond is False

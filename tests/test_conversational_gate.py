from __future__ import annotations

from core.conversational_gate import (
    ConversationalGate,
    GateState,
    SpeechSignals,
)


def test_self_playback_echo_is_suppressed():
    gate = ConversationalGate()
    gate.transition(GateState.SPEAKING, now=100.0)
    dec = gate.evaluate(
        SpeechSignals(
            asr_text="Sure, opening Spotify now.",
            asr_confidence=0.92,
            echo_similarity=0.82,
            playback_active=True,
            timestamp=100.5,
        )
    )
    assert dec.is_addressed is False
    assert dec.should_respond is False
    assert dec.speaker_identity == "zaya_playback"


def test_unrelated_meeting_and_ambient_speech_suppressed():
    gate = ConversationalGate()
    ambient_cases = [
        SpeechSignals(asr_text="He said we should ship tomorrow", asr_confidence=0.9, device_directed_score=0.2, in_meeting=True, timestamp=10.0),
        SpeechSignals(asr_text="Everyone on the call can you see my screen", asr_confidence=0.9, device_directed_score=0.3, in_meeting=True, timestamp=12.0),
        SpeechSignals(asr_text="Pass the water please", asr_confidence=0.85, device_directed_score=0.1, media_playing=True, timestamp=14.0),
        SpeechSignals(asr_text="Open the window", asr_confidence=0.8, device_directed_score=0.15, media_playing=True, timestamp=16.0),
    ]
    for sig in ambient_cases:
        dec = gate.evaluate(sig)
        assert dec.should_respond is False
        assert dec.is_addressed is False


def test_direct_wake_and_followup_without_repeating_wake_word():
    gate = ConversationalGate(follow_up_window_s=8.0)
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
    assert dec1.should_respond is True
    assert dec1.action_authorized is True

    gate.transition(GateState.FOLLOW_UP, now=52.0)
    dec2 = gate.evaluate(
        SpeechSignals(
            asr_text="What about memory?",
            asr_confidence=0.9,
            wake_word_confidence=0.0,
            device_directed_score=0.75,
            timestamp=55.0,
        ),
        policy_allows_action=True,
    )
    assert dec2.is_addressed is True
    assert dec2.should_respond is True

    # After follow-up window expires, non-wake speech is suppressed
    dec3 = gate.evaluate(
        SpeechSignals(
            asr_text="Yeah I told him yesterday",
            asr_confidence=0.9,
            wake_word_confidence=0.0,
            device_directed_score=0.2,
            timestamp=70.0,
        )
    )
    assert dec3.should_respond is False


def test_owner_barge_in_cancels_playback():
    gate = ConversationalGate()
    gate.transition(GateState.SPEAKING, now=200.0)
    dec = gate.evaluate(
        SpeechSignals(
            asr_text="Zaya stop",
            asr_confidence=0.92,
            wake_word_confidence=0.88,
            echo_similarity=0.1,
            playback_active=True,
            device_directed_score=0.9,
            timestamp=200.4,
        )
    )
    assert dec.state == GateState.INTERRUPTED
    assert dec.cancel_playback is True
    assert dec.is_addressed is True


def test_speaker_identity_never_authorizes_privileged_action_alone():
    gate = ConversationalGate()
    dec = gate.evaluate(
        SpeechSignals(
            asr_text="Zaya delete all files",
            asr_confidence=0.96,
            wake_word_confidence=0.95,
            device_directed_score=0.95,
            speaker_id="owner",
            speaker_confidence=0.99,
            timestamp=300.0,
        ),
        policy_allows_action=False,
    )
    assert dec.speaker_identity == "owner"
    assert dec.is_addressed is True
    assert dec.action_authorized is False

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from core.event_bus import bus


class GateState(str, Enum):
    IDLE = "IDLE"
    CANDIDATE = "CANDIDATE"
    ADDRESSED = "ADDRESSED"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    SPEAKING = "SPEAKING"
    FOLLOW_UP = "FOLLOW_UP"
    INTERRUPTED = "INTERRUPTED"
    COOLDOWN = "COOLDOWN"


@dataclass(frozen=True)
class SpeechSignals:
    """Provider-independent acoustic, contextual, and optional visual signals."""

    vad_active: bool = True
    asr_text: str = ""
    asr_confidence: float = 0.0
    wake_word_confidence: float = 0.0
    echo_similarity: float = 0.0
    playback_active: bool = False
    device_directed_score: float = 0.0
    speaker_id: str = "unknown"
    speaker_confidence: float = 0.0
    visual_attention_score: float = 0.0
    media_playing: bool = False
    in_meeting: bool = False
    timestamp: Optional[float] = None


@dataclass(frozen=True)
class GateDecision:
    """Explicitly separates speaker identity, addressee detection, and action authorization."""

    state: GateState
    speaker_identity: str
    is_addressed: bool
    action_authorized: bool
    should_respond: bool
    should_clarify: bool
    cancel_playback: bool
    addressee_confidence: float
    reason: str


_DIRECT_WAKE_RE = re.compile(r"\b(zaya|hey zaya|ok zaya|jarvis)\b", re.IGNORECASE)
_COMMAND_PREFIX_RE = re.compile(
    r"^(open|close|play|pause|stop|mute|unmute|set|check|what|who|when|where|why|how|can you|could you|please|tell me|remind|send|call|search|run)\b",
    re.IGNORECASE,
)
_AMBIENT_CHATTER_RE = re.compile(
    r"\b(he said|she said|they were|i told him|i told her|pass the|excuse me|are you guys|everyone on the call|let's sync)\b",
    re.IGNORECASE,
)


class ConversationalGate:
    """Shared provider-independent speech authorization gate across Gemini Live, local speech, desktop, and Android."""

    def __init__(
        self,
        *,
        follow_up_window_s: float = 10.0,
        cooldown_s: float = 1.2,
        echo_threshold: float = 0.68,
        address_threshold: float = 0.58,
        clarify_threshold: float = 0.44,
    ) -> None:
        self.follow_up_window_s = follow_up_window_s
        self.cooldown_s = cooldown_s
        self.echo_threshold = echo_threshold
        self.address_threshold = address_threshold
        self.clarify_threshold = clarify_threshold

        self._lock = threading.RLock()
        self._state = GateState.IDLE
        self._last_addressed_at: float = 0.0
        self._last_playback_ended_at: float = 0.0
        self._cooldown_until: float = 0.0
        self._recent_turns: list[tuple[float, str]] = []

    @property
    def state(self) -> GateState:
        with self._lock:
            return self._state

    def transition(self, new_state: GateState, now: Optional[float] = None) -> GateState:
        ts = now if now is not None else time.time()
        with self._lock:
            prev = self._state
            if prev == GateState.SPEAKING and new_state != GateState.SPEAKING:
                self._last_playback_ended_at = ts
            if new_state == GateState.COOLDOWN:
                self._cooldown_until = ts + self.cooldown_s
            self._state = new_state
            if prev != new_state:
                bus.publish("voice.gate.state", prev=prev.value, state=new_state.value, ts=ts)
            return new_state

    def evaluate(
        self,
        signals: SpeechSignals,
        *,
        policy_allows_action: bool = False,
    ) -> GateDecision:
        """Evaluate whether speech is directed at Zaya, who is speaking, and if action is authorized.

        Note: speaker_confidence / speaker_identity NEVER grants action_authorized on its own;
        action_authorized strictly requires explicit policy/owner authorization.
        """
        now = signals.timestamp if signals.timestamp is not None else time.time()
        text = (signals.asr_text or "").strip()

        with self._lock:
            # Expire follow-up window or cooldown
            if self._state == GateState.COOLDOWN and now >= self._cooldown_until:
                self._state = GateState.IDLE
            elif self._state == GateState.FOLLOW_UP and (now - self._last_addressed_at) > self.follow_up_window_s:
                self._state = GateState.IDLE

            speaker_id = (
                signals.speaker_id
                if signals.speaker_confidence >= 0.72 and signals.speaker_id
                else "unknown"
            )

            # 1. Acoustic echo & self-playback suppression
            recent_tts_tail = (now - self._last_playback_ended_at) < 0.45
            if signals.echo_similarity >= self.echo_threshold or (
                (signals.playback_active or self._state == GateState.SPEAKING or recent_tts_tail)
                and signals.echo_similarity >= 0.45
                and signals.wake_word_confidence < 0.75
            ):
                return GateDecision(
                    state=self._state,
                    speaker_identity="zaya_playback",
                    is_addressed=False,
                    action_authorized=False,
                    should_respond=False,
                    should_clarify=False,
                    cancel_playback=False,
                    addressee_confidence=0.0,
                    reason="suppressed_self_playback_echo",
                )

            if not signals.vad_active and not text:
                return GateDecision(
                    state=self._state,
                    speaker_identity=speaker_id,
                    is_addressed=False,
                    action_authorized=False,
                    should_respond=False,
                    should_clarify=False,
                    cancel_playback=False,
                    addressee_confidence=0.0,
                    reason="no_voice_activity",
                )

            # 2. Genuine owner barge-in while Zaya is SPEAKING
            if self._state == GateState.SPEAKING:
                barge_in = (
                    signals.wake_word_confidence >= 0.65
                    or bool(_DIRECT_WAKE_RE.search(text))
                    or (
                        signals.echo_similarity < 0.25
                        and signals.asr_confidence >= 0.70
                        and signals.device_directed_score >= 0.65
                        and len(text.split()) >= 1
                    )
                )
                if barge_in:
                    self._state = GateState.INTERRUPTED
                    self._last_addressed_at = now
                    return GateDecision(
                        state=GateState.INTERRUPTED,
                        speaker_identity=speaker_id,
                        is_addressed=True,
                        action_authorized=bool(policy_allows_action),
                        should_respond=True,
                        should_clarify=False,
                        cancel_playback=True,
                        addressee_confidence=max(signals.wake_word_confidence, signals.device_directed_score, 0.75),
                        reason="owner_interruption_barge_in",
                    )
                return GateDecision(
                    state=GateState.SPEAKING,
                    speaker_identity=speaker_id,
                    is_addressed=False,
                    action_authorized=False,
                    should_respond=False,
                    should_clarify=False,
                    cancel_playback=False,
                    addressee_confidence=0.1,
                    reason="background_speech_during_playback",
                )

            # 3. Compute addressee confidence
            in_follow_up = (
                self._state in {GateState.FOLLOW_UP, GateState.LISTENING, GateState.ADDRESSED}
                and (now - self._last_addressed_at) <= self.follow_up_window_s
            )
            has_wake = signals.wake_word_confidence >= 0.65 or bool(_DIRECT_WAKE_RE.search(text))
            looks_like_command = bool(_COMMAND_PREFIX_RE.match(text))
            looks_like_ambient = bool(_AMBIENT_CHATTER_RE.search(text))

            score = 0.0
            if has_wake:
                score += 0.65
            score += 0.35 * max(0.0, min(1.0, signals.device_directed_score))
            if in_follow_up:
                score += 0.35
            if looks_like_command:
                score += 0.15
            if signals.visual_attention_score >= 0.6:
                score += 0.12
            if signals.asr_confidence > 0.0 and signals.asr_confidence < 0.35 and not has_wake:
                score -= 0.18
            if looks_like_ambient and not has_wake:
                score -= 0.35
            if (signals.in_meeting or signals.media_playing) and not has_wake and not in_follow_up:
                score -= 0.25

            score = max(0.0, min(1.0, score))

            if score >= self.address_threshold:
                self._state = GateState.ADDRESSED
                self._last_addressed_at = now
                self._recent_turns.append((now, text))
                self._recent_turns = self._recent_turns[-10:]
                return GateDecision(
                    state=GateState.ADDRESSED,
                    speaker_identity=speaker_id,
                    is_addressed=True,
                    action_authorized=bool(policy_allows_action),
                    should_respond=True,
                    should_clarify=False,
                    cancel_playback=False,
                    addressee_confidence=round(score, 3),
                    reason="addressed_to_zaya",
                )

            # Uncertain borderline direct request -> clarify only if plausible command & not in meeting/media
            if (
                score >= self.clarify_threshold
                and looks_like_command
                and not signals.in_meeting
                and not signals.media_playing
                and not looks_like_ambient
            ):
                self._state = GateState.CANDIDATE
                return GateDecision(
                    state=GateState.CANDIDATE,
                    speaker_identity=speaker_id,
                    is_addressed=False,
                    action_authorized=False,
                    should_respond=False,
                    should_clarify=True,
                    cancel_playback=False,
                    addressee_confidence=round(score, 3),
                    reason="uncertain_plausible_request",
                )

            return GateDecision(
                state=self._state,
                speaker_identity=speaker_id,
                is_addressed=False,
                action_authorized=False,
                should_respond=False,
                should_clarify=False,
                cancel_playback=False,
                addressee_confidence=round(score, 3),
                reason="suppressed_unrelated_speech",
            )


_global_gate: Optional[ConversationalGate] = None


def get_conversational_gate() -> ConversationalGate:
    global _global_gate
    if _global_gate is None:
        _global_gate = ConversationalGate()
    return _global_gate

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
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
    explicit_input: bool = False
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


# Vocative wake-word patterns: only match direct addressing, NOT third-person mentions like "about Zaya"
_VOCATIVE_START_RE = re.compile(
    r"^(?:hey|ok|okay|hi|yo|hello|namaste|sunana|oye)?[,:]?\s*(?:zaya|jarvis)(?:[,:!\s?]|$)",
    re.IGNORECASE,
)
_VOCATIVE_END_RE = re.compile(r",\s*(?:zaya|jarvis)[?!.,\s]*$", re.IGNORECASE)

_COMMAND_PREFIX_RE = re.compile(
    r"^(open|close|play|pause|stop|mute|unmute|set|check|status|what|who|when|where|why|how|"
    r"can you|could you|would you|will you|please|tell me|remind|send|call|search|run|"
    r"go|enter|activate|switch|turn|show|find|create|write|type|save|remember|forget|"
    r"delete|read|explain|help|summarize|list|lock|restart|shutdown|standby|"
    r"i need|i want|good morning|good afternoon|good evening|hello|hey|hi|"
    r"k\s*xa|ke\s*xa|sanchai|khol|banda|batao|sunana|kya)\b",
    re.IGNORECASE,
)
_AMBIENT_CHATTER_RE = re.compile(
    r"\b(he said|she said|they were|i told him|i told her|about zaya|about jarvis|"
    r"pass the|excuse me|are you guys|everyone on the call|let's sync|in the movie)\b",
    re.IGNORECASE,
)


_THIRD_PERSON_FOLLOW_RE = re.compile(
    r"^(?:zaya|jarvis)\s+(?:is|was|are|were|in|on|at|has|had|said|did|does|will|would|can't|couldn't)\b",
    re.IGNORECASE,
)

_DISMISSAL_RE = re.compile(
    r"^(?:i\s+(?:don'?t|do\s+not)\s+need\s+you|i\s+(?:won'?t|will\s+not)\s+change\s+my\s+mind|"
    r"leave\s+me\s+alone|never\s*mind|that'?s\s+all|that\s+is\s+all|no\s+thanks|"
    r"you\s+can\s+stop|stop\s+talking|be\s+quiet|go\s+away|not\s+now|nothing\s+else)\b[.,!\s]*$",
    re.IGNORECASE,
)


def is_dismissal(text: str) -> bool:
    """Return True when the owner is closing/dismissing the conversation."""
    clean = (text or "").strip()
    if not clean:
        return False
    return bool(_DISMISSAL_RE.match(clean))


def is_vocative_wake(text: str) -> bool:
    """Return True only when Zaya/JARVIS is directly addressed, not merely mentioned."""
    clean = (text or "").strip()
    if not clean:
        return False
    if _THIRD_PERSON_FOLLOW_RE.match(clean):
        return False
    m = _VOCATIVE_START_RE.match(clean)
    if m:
        # Name-at-start followed by ordinary words is a mention ("Zaya sings
        # beautifully") unless what follows is a command/question form.
        rest = clean[m.end():].strip(" ,.!?")
        if rest and not _COMMAND_PREFIX_RE.match(rest) \
                and not re.match(r"^(?:can|could|would|will)\s+(?:you|u)\b", rest, re.IGNORECASE):
            return False
        return True
    return bool(_VOCATIVE_END_RE.search(clean))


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
        self._dismissed_until: float = 0.0
        self._last_event_ts: float = 0.0
        self._active_speaker_id: Optional[str] = None
        self._recent_turns: list[tuple[float, str]] = []

    def close_conversation(self, now: Optional[float] = None, *, dismissal_cooldown_s: float = 15.0) -> None:
        """Close the active conversation and suppress follow-ups until genuinely addressed again."""
        ts = now if now is not None else time.time()
        with self._lock:
            prev = self._state
            self._state = GateState.IDLE
            self._active_speaker_id = None
            self._last_addressed_at = 0.0
            self._cooldown_until = ts + self.cooldown_s
            self._dismissed_until = ts + max(0.0, dismissal_cooldown_s)
        if prev != GateState.IDLE:
            bus.publish("voice.gate.state", prev=prev.value, state=GateState.IDLE.value, ts=ts)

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
            if new_state == GateState.IDLE:
                self._active_speaker_id = None
            self._state = new_state
        if prev != new_state:
            bus.publish("voice.gate.state", prev=prev.value, state=new_state.value, ts=ts)
        return new_state

    def evaluate(
        self,
        signals: SpeechSignals,
        *,
        policy_allows_action: bool = False,
        require_wake: bool = True,
    ) -> GateDecision:
        """Evaluate whether speech is directed at Zaya, who is speaking, and if action is authorized.

        speaker_confidence / speaker_identity NEVER grants action_authorized on its own;
        action_authorized strictly requires explicit policy/owner authorization.
        """
        now = signals.timestamp if signals.timestamp is not None else time.time()
        text = (signals.asr_text or "").strip()

        with self._lock:
            # Reject stale / out-of-order audio events. A single far-future
            # timestamp (skewed device clock) must not poison the watermark
            # forever: if real time is more than a skew bound behind it,
            # resync instead of rejecting every subsequent event.
            if self._last_event_ts > 0.0 and now < (self._last_event_ts - 0.25):
                if now >= self._last_event_ts - 60.0:
                    return GateDecision(
                        state=self._state,
                        speaker_identity="unknown",
                        is_addressed=False,
                        action_authorized=False,
                        should_respond=False,
                        should_clarify=False,
                        cancel_playback=False,
                        addressee_confidence=0.0,
                        reason="stale_out_of_order_timestamp",
                    )
                self._last_event_ts = now
            else:
                self._last_event_ts = max(self._last_event_ts, now)

            # Expire follow-up window or cooldown (and stale addressed states)
            if self._state == GateState.COOLDOWN and now >= self._cooldown_until:
                self._state = GateState.IDLE
                self._active_speaker_id = None
            elif self._state in {GateState.FOLLOW_UP, GateState.ADDRESSED, GateState.LISTENING,
                                 GateState.CANDIDATE, GateState.INTERRUPTED} \
                    and (now - self._last_addressed_at) > self.follow_up_window_s:
                self._state = GateState.IDLE
                self._active_speaker_id = None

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

            if 0.0 < signals.asr_confidence < 0.35:
                return GateDecision(
                    state=self._state, speaker_identity=speaker_id, is_addressed=False,
                    action_authorized=False, should_respond=False, should_clarify=signals.explicit_input,
                    cancel_playback=False, addressee_confidence=0.0, reason="low_asr_confidence",
                )

            has_vocative = is_vocative_wake(text)
            has_wake = signals.wake_word_confidence >= 0.65 or has_vocative or signals.explicit_input

            # 2. Genuine owner barge-in while Zaya is SPEAKING (never attribute unknown speaker to owner)
            if self._state == GateState.SPEAKING:
                is_verified_owner = speaker_id == "owner" and signals.speaker_confidence >= 0.72
                barge_in = (
                    (has_wake and signals.echo_similarity < 0.45)
                    or (
                        is_verified_owner
                        and signals.echo_similarity < 0.25
                        and signals.asr_confidence >= 0.70
                        and signals.device_directed_score >= 0.65
                    )
                )
                if barge_in:
                    self._state = GateState.INTERRUPTED
                    self._last_addressed_at = now
                    self._active_speaker_id = speaker_id if speaker_id != "unknown" else None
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

            # 3. Conversational dismissal / closure (after SPEAKING barge-in check)
            if is_dismissal(text):
                was_active = (
                    self._state in {GateState.ADDRESSED, GateState.LISTENING, GateState.FOLLOW_UP, GateState.INTERRUPTED}
                    and (now - self._last_addressed_at) <= self.follow_up_window_s
                ) or (self._last_addressed_at > 0.0 and (now - self._last_addressed_at) <= self.follow_up_window_s)
                already_dismissed = now < self._dismissed_until and not has_wake
                self._state = GateState.IDLE
                self._active_speaker_id = None
                self._last_addressed_at = 0.0
                self._cooldown_until = now + self.cooldown_s
                self._dismissed_until = now + 15.0
                if already_dismissed or not was_active:
                    return GateDecision(
                        state=GateState.IDLE,
                        speaker_identity=speaker_id,
                        is_addressed=False,
                        action_authorized=False,
                        should_respond=False,
                        should_clarify=False,
                        cancel_playback=False,
                        addressee_confidence=0.0,
                        reason="already_dismissed",
                    )
                return GateDecision(
                    state=GateState.IDLE,
                    speaker_identity=speaker_id,
                    is_addressed=True,
                    action_authorized=False,
                    should_respond=True,
                    should_clarify=False,
                    cancel_playback=True,
                    addressee_confidence=0.85,
                    reason="conversation_dismissed",
                )

            if now < self._dismissed_until and not has_wake:
                return GateDecision(
                    state=GateState.IDLE,
                    speaker_identity=speaker_id,
                    is_addressed=False,
                    action_authorized=False,
                    should_respond=False,
                    should_clarify=False,
                    cancel_playback=False,
                    addressee_confidence=0.0,
                    reason="dismissed_cooldown_active",
                )

            # 4. Follow-up participant binding & ambient invalidation
            looks_like_ambient = bool(_AMBIENT_CHATTER_RE.search(text))
            if self._state == GateState.FOLLOW_UP and looks_like_ambient and not has_wake:
                self._state = GateState.IDLE
                self._active_speaker_id = None

            speaker_matches_followup = (
                self._active_speaker_id is not None and speaker_id == self._active_speaker_id
            )
            in_follow_up = (
                self._state in {GateState.FOLLOW_UP, GateState.LISTENING, GateState.ADDRESSED, GateState.INTERRUPTED}
                and (now - self._last_addressed_at) <= self.follow_up_window_s
                and speaker_matches_followup
            )
            looks_like_command = bool(_COMMAND_PREFIX_RE.match(text)) or text.endswith("?")

            score = 0.0
            if has_wake:
                score += 0.65
            score += 0.35 * max(0.0, min(1.0, signals.device_directed_score))
            if in_follow_up:
                score += 0.35
            if looks_like_command:
                score += 0.15
                if (
                    not require_wake
                    and not signals.media_playing
                    and not signals.in_meeting
                    and not looks_like_ambient
                    and signals.device_directed_score >= 0.65
                    and len(text.split()) >= 2
                ):
                    score += 0.25
            if signals.visual_attention_score >= 0.6:
                score += 0.12
            if looks_like_ambient and not has_wake:
                score -= 0.40
            if (signals.in_meeting or signals.media_playing) and not has_wake and not in_follow_up:
                score -= 0.25

            score = max(0.0, min(1.0, score))

            word_count = len(text.split())
            if word_count <= 2 and not has_wake and not in_follow_up and not (looks_like_command and (not require_wake or signals.device_directed_score >= 0.85)):
                score = min(score, 0.30)

            if score >= self.address_threshold:
                self._state = GateState.ADDRESSED
                self._last_addressed_at = now
                if speaker_id != "unknown":
                    self._active_speaker_id = speaker_id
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

    def evaluate_from_echo_guard(
        self,
        echo_guard: Any,
        pcm: Any,
        sr: int,
        level: float,
        *,
        asr_text: str = "",
        asr_confidence: float = 0.0,
        wake_word_confidence: float = 0.0,
        device_directed_score: float = 0.0,
        speaker_id: str = "unknown",
        speaker_confidence: float = 0.0,
        playback_active: bool = False,
        policy_allows_action: bool = False,
        now: Optional[float] = None,
    ) -> GateDecision:
        """Bridge real PCM audio + EchoGuard similarity into ConversationalGate."""
        ts = now if now is not None else time.time()
        # EchoGuard history is timestamped with time.monotonic(); feeding it
        # wall-clock times makes every entry "from the future" and disables
        # echo suppression. When the caller supplies one clock (tests), use
        # it for both; otherwise each side keeps its own clock.
        guard_ts = ts if now is not None else time.monotonic()
        is_user = echo_guard.is_user_speech(pcm, sr, level, when=guard_ts)
        sim = float(getattr(echo_guard, "last_similarity", 0.0))
        return self.evaluate(
            SpeechSignals(
                vad_active=bool(is_user),
                asr_text=asr_text,
                asr_confidence=asr_confidence,
                wake_word_confidence=wake_word_confidence,
                echo_similarity=sim,
                playback_active=playback_active,
                device_directed_score=device_directed_score,
                speaker_id=speaker_id,
                speaker_confidence=speaker_confidence,
                timestamp=ts,
            ),
            policy_allows_action=policy_allows_action,
        )


_global_gate: Optional[ConversationalGate] = None


def get_conversational_gate() -> ConversationalGate:
    global _global_gate
    if _global_gate is None:
        _global_gate = ConversationalGate()
    return _global_gate

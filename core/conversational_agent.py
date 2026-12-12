"""Zaya Conversational Intelligence & Follow-up Resolution Engine.
Resolves context-dependent follow-up queries, prevents assistant feedback loops,
handles audio playback vs task cancellation, and enforces safety gates on ambiguous references.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from core import audit


@dataclass
class ConversationTurn:
    speaker: str  # "user" or "zaya"
    text: str
    timestamp: float = field(default_factory=time.time)
    options: list[str] = field(default_factory=list)
    action_pending: dict[str, Any] | None = None


@dataclass
class FollowUpResolution:
    resolved_text: str
    intent: str  # "normal", "clarify", "repeat", "summarize", "select_option", "stop_speech", "cancel_task", "continue"
    selected_option: str | None = None
    requires_confirmation: bool = False
    confirmation_reason: str | None = None
    confidence: float = 1.0


class ConversationalAgent:
    """Manages short-term conversation context, resolves contextual references,
    prevents acoustic feedback loops, and disarms prompt injections.
    """

    MAX_HISTORY_TURNS = 5
    ECHO_WINDOW_SECONDS = 8.0
    # Control commands spoken while Zaya is talking are real commands, not
    # echoes. They are resolved before the acoustic echo guard.
    STOP_SPEECH_RE = re.compile(
        r"^(?:stop\s+speaking|be\s+quiet|silence|stop\s+talking|shut\s+up|mute)$", re.IGNORECASE)
    CANCEL_TASK_RE = re.compile(
        r"^(?:cancel\s+task|abort\s+task|stop\s+the\s+task|cancel\s+running\s+task|stop\s+task)$", re.IGNORECASE)
    BARE_CONTROL_RE = re.compile(r"^(?:cancel|stop|abort)$", re.IGNORECASE)
    CONTINUE_RE = re.compile(r"^(?:continue|go\s+ahead|proceed|yes\s+continue)$", re.IGNORECASE)
    CONFIRM_YES_RE = re.compile(r"^(?:yes|yep|yeah|sure|confirm|confirmed|ok|okay)\b", re.IGNORECASE)
    CONFIRM_NO_RE = re.compile(r"^(?:no|nope|never\s*mind|forget\s+it|don't)\b", re.IGNORECASE)

    def __init__(self) -> None:
        self.history: list[ConversationTurn] = []
        self._recent_zaya_utterances: list[tuple[str, float]] = []

    def sanitize_text(self, text: str) -> str:
        # Redact password phrases like "password is ..." or "password: ..."
        text = re.sub(r'(?i)\b(?:password|pass|pin)\s+(?:is|was)\s+[^\s,;]+', 'password is [REDACTED]', text)
        text = re.sub(r'(?i)\b(?:api[_\s-]?key|token|secret|password|bearer)\s*[:=]\s*[^\s,;]+', '[REDACTED]', text)
        text = re.sub(r'\bAIza[\w-]{15,}\b', '[REDACTED]', text)
        return audit.redact(text)

    def record_user_turn(self, text: str) -> None:
        sanitized = self.sanitize_text(text.strip())
        self.history.append(ConversationTurn(speaker="user", text=sanitized))
        self._prune_history()

    def record_assistant_turn(self, text: str, options: list[str] | None = None, action_pending: dict | None = None) -> None:
        clean = text.strip()
        self.history.append(ConversationTurn(
            speaker="zaya",
            text=clean,
            options=options or [],
            action_pending=action_pending
        ))
        now = time.time()
        self._recent_zaya_utterances.append((clean.lower(), now))
        # Keep only recent utterances within echo window
        self._recent_zaya_utterances = [u for u in self._recent_zaya_utterances if now - u[1] <= self.ECHO_WINDOW_SECONDS * 2]
        self._prune_history()

    def _prune_history(self) -> None:
        if len(self.history) > self.MAX_HISTORY_TURNS:
            self.history = self.history[-self.MAX_HISTORY_TURNS:]

    @staticmethod
    def _normalize_for_echo(text: str) -> str:
        """Lowercase, drop punctuation and collapse whitespace for comparison."""
        return " ".join(re.sub(r"[^\w\s]", " ", str(text or "").lower()).split())

    def is_acoustic_feedback_loop(self, recognized_text: str) -> bool:
        """Detects if incoming speech is a substantial acoustic echo of what
        Zaya just spoke. Short control words are handled before this guard by
        ``resolve_follow_up`` so a real "stop" is never mistaken for an echo.
        """
        clean = self._normalize_for_echo(recognized_text)
        if len(clean) < 4:
            return False
        clean_tokens = set(clean.split())
        if not clean_tokens:
            return False

        now = time.time()
        for utterance, timestamp in self._recent_zaya_utterances:
            if now - timestamp > self.ECHO_WINDOW_SECONDS:
                continue
            spoken = self._normalize_for_echo(utterance)
            if not spoken:
                continue
            spoken_tokens = set(spoken.split())
            length_ratio = min(len(clean), len(spoken)) / max(len(clean), len(spoken))
            # Normalise by the *shorter* side: overlap relative to the incoming
            # tokens alone scores 1.0 for any short command that merely occurs
            # inside a long Zaya utterance ("chrome" inside a long reply).
            denom = min(len(clean_tokens), len(spoken_tokens))
            token_overlap = len(clean_tokens & spoken_tokens) / denom if denom else 0.0
            # Require substantial overlap *and* comparable length before
            # treating input as an echo.
            if length_ratio < 0.5 or token_overlap < 0.8:
                continue
            if (clean in spoken or spoken in clean
                    or token_overlap >= 0.8):
                return True
        return False

    def _resolve_control_intent(
        self,
        raw: str,
        clean: str,
        is_task_running: bool,
        last_zaya: ConversationTurn | None,
    ) -> FollowUpResolution | None:
        """Resolve owner control commands before the echo guard can swallow
        them; an echo of Zaya saying "stop" must not suppress a real stop.
        """
        if self.STOP_SPEECH_RE.match(clean):
            return FollowUpResolution(resolved_text="stop speaking", intent="stop_speech", confidence=1.0)
        if self.CANCEL_TASK_RE.match(clean):
            return FollowUpResolution(resolved_text="cancel task", intent="cancel_task", confidence=1.0)
        if self.BARE_CONTROL_RE.match(clean):
            if is_task_running:
                return FollowUpResolution(resolved_text="cancel task", intent="cancel_task", confidence=0.9)
            return FollowUpResolution(resolved_text="stop speaking", intent="stop_speech", confidence=0.9)

        if self.CONTINUE_RE.match(clean):
            is_consequential = bool(
                last_zaya and last_zaya.action_pending
                and last_zaya.action_pending.get('consequential', False)
            )
            return FollowUpResolution(
                resolved_text="continue",
                intent="continue",
                requires_confirmation=is_consequential,
                confirmation_reason=(
                    "Please explicitly confirm the specific action before proceeding."
                    if is_consequential else None
                ),
                confidence=0.9 if (last_zaya and last_zaya.action_pending) else 0.8,
            )

        # Explicit confirmation of a pending, potentially consequential action.
        if last_zaya is not None and last_zaya.action_pending:
            if self.CONFIRM_YES_RE.match(clean):
                return FollowUpResolution(resolved_text="confirm", intent="confirm", confidence=0.95)
            if self.CONFIRM_NO_RE.match(clean):
                return FollowUpResolution(resolved_text="cancel", intent="cancel", confidence=0.95)
        return None

    def resolve_follow_up(self, user_input: str, is_task_running: bool = False) -> FollowUpResolution:
        """Resolves follow-up queries against conversation context and task state."""
        raw = user_input.strip()
        clean = raw.lower()

        last_zaya = next((t for t in reversed(self.history) if t.speaker == "zaya"), None)

        # 1. Control intents first: "stop"/"cancel"/"continue"/confirmation
        #    are commands even if Zaya recently spoke the same words.
        control = self._resolve_control_intent(raw, clean, is_task_running, last_zaya)
        if control is not None:
            return control

        # 2. Acoustic echo guard (requires substantial overlap)
        if self.is_acoustic_feedback_loop(raw):
            return FollowUpResolution(
                resolved_text="",
                intent="echo_ignored",
                confidence=0.0
            )

        # 3. Memory Operations (Consent, Query, Update, Exclusion, Clear)
        if clean.startswith("remember this preference") or clean.startswith("remember that") or clean.startswith("remember to") or clean.startswith("remember "):
            content = re.sub(r"(?i)^remember\s+(?:this\s+preference[:\s]*|that\s+|to\s+)?", "", raw).strip()
            return FollowUpResolution(
                resolved_text=content,
                intent="remember",
                confidence=0.95
            )

        if clean.startswith("what do you remember") or clean.startswith("tell me what you remember"):
            query = re.sub(r"(?i)^(?:what\s+do\s+you\s+remember|tell\s+me\s+what\s+you\s+remember)\s*(?:about\s+)?", "", raw).strip()
            return FollowUpResolution(
                resolved_text=query,
                intent="query_memory",
                confidence=0.95
            )

        if clean in {"do not remember this", "don't remember this", "do not remember that", "don't remember that", "forget this"}:
            return FollowUpResolution(
                resolved_text="",
                intent="refuse_memory",
                confidence=1.0
            )

        if clean.startswith("stop using this information") or clean.startswith("stop using that") or clean.startswith("stop using "):
            target = re.sub(r"(?i)^stop\s+using\s+(?:this\s+information|that|this)?\s*", "", raw).strip()
            return FollowUpResolution(
                resolved_text=target or "current_topic",
                intent="stop_using_memory",
                confidence=0.95
            )

        if clean in {"clear my saved memories", "clear saved memories", "clear all memories", "wipe my memories"}:
            return FollowUpResolution(
                resolved_text="clear memories",
                intent="clear_memory",
                requires_confirmation=True,
                confirmation_reason="Clearing memories will permanently delete all stored preferences and project notes.",
                confidence=1.0
            )

        if clean.startswith("update that memory") or clean.startswith("update memory"):
            val = re.sub(r"(?i)^update\s+(?:that\s+memory|memory)[:\s]*", "", raw).strip()
            return FollowUpResolution(
                resolved_text=val,
                intent="update_memory",
                confidence=0.95
            )

        # 4. "Explain that again" / "Say that again"
        if clean in {"explain that again", "explain again", "say that again", "repeat that", "what did you say", "repeat"}:
            if last_zaya:
                return FollowUpResolution(
                    resolved_text=f"Please re-explain: {last_zaya.text}",
                    intent="repeat",
                    confidence=0.95
                )
            return FollowUpResolution(
                resolved_text=user_input,
                intent="normal",
                confidence=0.5
            )

        # 5. "Make it shorter" / "Summarize that"
        if clean in {"make it shorter", "summarize that", "shorter please", "too long", "give me the short version", "tldr"}:
            if last_zaya:
                return FollowUpResolution(
                    resolved_text=f"Summarize this in 1-2 short sentences: {last_zaya.text}",
                    intent="summarize",
                    confidence=0.95
                )
            return FollowUpResolution(
                resolved_text=user_input,
                intent="normal",
                confidence=0.5
            )

        # 6. Option selection: "Do the second option", "Option 1", "Pick the first"
        option_match = re.fullmatch(r"(?:do|pick|choose|select|take|use)?\s*(?:the\s+)?(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|option\s+[1-5]|[1-5])(?:\s+(?:one|option))?\.?", clean)
        if option_match and last_zaya and (last_zaya.options or self._extract_options_from_text(last_zaya.text)):
            available_options = last_zaya.options or self._extract_options_from_text(last_zaya.text)
            ord_str = option_match.group(1).replace("option", "").strip()
            idx = self._ordinal_to_index(ord_str)

            if 0 <= idx < len(available_options):
                chosen = available_options[idx]
                # Check if chosen option is consequential
                consequential = any(w in chosen.lower() for w in {"delete", "purchase", "pay", "send", "transfer", "wipe"})
                return FollowUpResolution(
                    resolved_text=chosen,
                    intent="select_option",
                    selected_option=chosen,
                    requires_confirmation=consequential,
                    confirmation_reason=f"Option '{chosen}' involves permanent changes or side effects." if consequential else None,
                    confidence=0.95
                )

        # Default: normal conversation turn
        return FollowUpResolution(
            resolved_text=user_input,
            intent="normal",
            confidence=1.0
        )

    def _ordinal_to_index(self, s: str) -> int:
        s = s.strip().lower()
        mapping = {
            "first": 0, "1st": 0, "1": 0,
            "second": 1, "2nd": 1, "2": 1,
            "third": 2, "3rd": 2, "3": 2,
            "fourth": 3, "4th": 3, "4": 3,
            "fifth": 4, "5th": 4, "5": 4,
        }
        return mapping.get(s, -1)

    def _extract_options_from_text(self, text: str) -> list[str]:
        """Extracts numbered or bulleted options from assistant response text."""
        options = []
        for line in text.splitlines():
            line = line.strip()
            # 1. Option / - Option / • Option
            m = re.match(r"^(?:[0-9]+[.)]|[-*•])\s+(.+)$", line)
            if m:
                options.append(m.group(1).strip())
        return options

    def assemble_prompt_context(self, user_query: str, max_chars: int = 1200) -> str:
        """Assembles bounded memory and knowledge context for the current user turn."""
        from core.personal_memory import get_memory_brain
        brain = get_memory_brain()
        mem_context = brain.assemble_context(user_query, max_chars=max_chars)
        know_context = brain.format_knowledge_for_context(user_query, max_chars=max_chars)
        parts = [p for p in (mem_context, know_context) if p]
        return "\n".join(parts)


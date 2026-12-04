from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional


class ProactiveAction(str, Enum):
    SILENT = "SILENT"
    PREPARE_CONTEXT = "PREPARE_CONTEXT"
    SUGGEST = "SUGGEST"
    NOTIFY_OWNER = "NOTIFY_OWNER"
    RUN_AUTHORIZED_ROUTINE = "RUN_AUTHORIZED_ROUTINE"
    INITIATE_MISSION = "INITIATE_MISSION"


@dataclass(frozen=True)
class CandidateIntervention:
    key: str
    kind: str  # deadline | failed_task | blocker | anomaly | urgent_message | routine
    summary: str
    urgency: float  # 0..1
    relevance: float  # 0..1
    confidence: float  # 0..1
    benefit: float  # 0..1
    interruption_cost: float  # 0..1
    authorized_routine: bool = False


class ProactiveScorer:
    """Deterministic proactive intervention scorer with cooldowns, quiet hours, and deduplication."""

    def __init__(self, *, cooldown_s: float = 300.0, max_per_hour: int = 6) -> None:
        self.cooldown_s = cooldown_s
        self.max_per_hour = max_per_hour
        self._last_sent: dict[str, float] = {}
        self._sent_times: list[float] = []

    def select(
        self,
        candidate: CandidateIntervention,
        *,
        quiet_hours: bool = False,
        owner_busy: bool = False,
        now: Optional[float] = None,
    ) -> ProactiveAction:
        ts = now if now is not None else time.time()
        self._sent_times = [t for t in self._sent_times if (ts - t) <= 3600.0]

        if candidate.authorized_routine and candidate.confidence >= 0.85:
            return ProactiveAction.RUN_AUTHORIZED_ROUTINE

        # Deduplicate & respect cooldown unless critical emergency
        last = self._last_sent.get(candidate.key)
        is_critical = candidate.urgency >= 0.92 and candidate.confidence >= 0.85
        if last is not None and (ts - last) < self.cooldown_s and not is_critical:
            return ProactiveAction.SILENT

        if len(self._sent_times) >= self.max_per_hour and not is_critical:
            return ProactiveAction.PREPARE_CONTEXT

        utility = (
            0.35 * candidate.urgency
            + 0.25 * candidate.relevance
            + 0.20 * candidate.confidence
            + 0.20 * candidate.benefit
            - 0.35 * candidate.interruption_cost
            - (0.25 if quiet_hours else 0.0)
            - (0.15 if owner_busy else 0.0)
        )

        if is_critical:
            self._record(candidate.key, ts)
            return ProactiveAction.NOTIFY_OWNER
        if utility >= 0.55 and not quiet_hours:
            self._record(candidate.key, ts)
            return ProactiveAction.NOTIFY_OWNER
        if utility >= 0.35 and not quiet_hours and not owner_busy:
            self._record(candidate.key, ts)
            return ProactiveAction.SUGGEST
        if utility >= 0.20:
            return ProactiveAction.PREPARE_CONTEXT
        return ProactiveAction.SILENT

    def _record(self, key: str, ts: float) -> None:
        self._last_sent[key] = ts
        self._sent_times.append(ts)


class PostconditionVerifier:
    """Independent postcondition verifier—never trusts generated text alone."""

    @staticmethod
    def verify_file_exists(path: Path | str, *, min_bytes: int = 1) -> tuple[bool, str]:
        p = Path(path)
        if not p.is_file():
            return False, f"missing_file:{p}"
        size = p.stat().st_size
        if size < min_bytes:
            return False, f"empty_or_small_file:{size}"
        return True, f"verified_file:{size}_bytes"

    @staticmethod
    def verify_command(returncode: int, stdout: str = "", expected_substring: str = "") -> tuple[bool, str]:
        if returncode != 0:
            return False, f"nonzero_exit:{returncode}"
        if expected_substring and expected_substring not in (stdout or ""):
            return False, f"missing_output:{expected_substring}"
        return True, "verified_command_ok"

    @staticmethod
    def verify_message_delivery(provider_message_id: Optional[str], state: str) -> tuple[bool, str]:
        if state in {"SUBMITTED", "DELIVERED"} and provider_message_id:
            return True, f"verified_message:{provider_message_id}"
        return False, f"unverified_message_state:{state}"

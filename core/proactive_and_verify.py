from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from core.runtime_paths import get_memory_dir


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
    urgency: float
    relevance: float
    confidence: float
    benefit: float
    interruption_cost: float
    authorized_routine: bool = False
    authorization_valid: bool = True


class ProactiveScorer:
    """Persistent, atomic proactive intervention scorer with bounded history,
    cooldowns (including critical-alert flooding protection), and delivery tracking.
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        cooldown_s: float = 300.0,
        critical_cooldown_s: float = 30.0,
        max_per_hour: int = 6,
        retention_s: float = 86400.0,
    ) -> None:
        self.cooldown_s = cooldown_s
        self.critical_cooldown_s = critical_cooldown_s
        self.max_per_hour = max_per_hour
        self.retention_s = retention_s
        if db_path is None:
            db_path = get_memory_dir() / "proactive_interventions.db"
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS proactive_interventions (
                intervention_key TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                claimed_at REAL NOT NULL,
                delivered_at REAL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def select(
        self,
        candidate: CandidateIntervention,
        *,
        quiet_hours: bool = False,
        owner_busy: bool = False,
        now: Optional[float] = None,
    ) -> ProactiveAction:
        ts = now if now is not None else time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM proactive_interventions WHERE claimed_at < ?", (ts - self.retention_s,))

                row = self._conn.execute(
                    "SELECT claimed_at FROM proactive_interventions WHERE intervention_key=?",
                    (candidate.key,),
                ).fetchone()
                last = float(row["claimed_at"]) if row else None

                if candidate.authorized_routine:
                    if not candidate.authorization_valid or candidate.confidence < 0.85:
                        self._conn.execute("COMMIT")
                        return ProactiveAction.SILENT
                    if last is not None and (ts - last) < self.cooldown_s:
                        self._conn.execute("COMMIT")
                        return ProactiveAction.SILENT
                    self._claim_locked(candidate.key, ProactiveAction.RUN_AUTHORIZED_ROUTINE, ts)
                    self._conn.execute("COMMIT")
                    return ProactiveAction.RUN_AUTHORIZED_ROUTINE

                is_critical = candidate.urgency >= 0.92 and candidate.confidence >= 0.85
                if last is not None:
                    min_gap = self.critical_cooldown_s if is_critical else self.cooldown_s
                    if (ts - last) < min_gap:
                        self._conn.execute("COMMIT")
                        return ProactiveAction.SILENT

                # Count *delivered* interventions: a claim that was never spoken
                # (busy owner, dropped utterance) must not consume the hourly cap.
                hour_count = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM proactive_interventions WHERE delivered_at IS NOT NULL AND delivered_at >= ? AND action IN (?, ?, ?)",
                    (ts - 3600.0, ProactiveAction.NOTIFY_OWNER.value, ProactiveAction.SUGGEST.value, ProactiveAction.RUN_AUTHORIZED_ROUTINE.value),
                ).fetchone()["cnt"]
                if hour_count >= self.max_per_hour and not is_critical:
                    self._conn.execute("COMMIT")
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
                    self._claim_locked(candidate.key, ProactiveAction.NOTIFY_OWNER, ts)
                    self._conn.execute("COMMIT")
                    return ProactiveAction.NOTIFY_OWNER
                if utility >= 0.55 and not quiet_hours:
                    self._claim_locked(candidate.key, ProactiveAction.NOTIFY_OWNER, ts)
                    self._conn.execute("COMMIT")
                    return ProactiveAction.NOTIFY_OWNER
                if utility >= 0.35 and not quiet_hours and not owner_busy:
                    self._claim_locked(candidate.key, ProactiveAction.SUGGEST, ts)
                    self._conn.execute("COMMIT")
                    return ProactiveAction.SUGGEST
                self._conn.execute("COMMIT")
                if utility >= 0.20:
                    return ProactiveAction.PREPARE_CONTEXT
                return ProactiveAction.SILENT
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _claim_locked(self, key: str, action: ProactiveAction, ts: float) -> None:
        self._conn.execute(
            """
            INSERT INTO proactive_interventions (intervention_key, action, claimed_at, delivered_at)
            VALUES (?, ?, ?, NULL)
            ON CONFLICT(intervention_key) DO UPDATE SET action=excluded.action, claimed_at=excluded.claimed_at, delivered_at=NULL
            """,
            (key, action.value, ts),
        )

    def confirm_delivered(self, key: str, now: Optional[float] = None) -> bool:
        ts = now if now is not None else time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE proactive_interventions SET delivered_at=? WHERE intervention_key=?",
                    (ts, key),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_unconfirmed_claims(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM proactive_interventions WHERE delivered_at IS NULL ORDER BY claimed_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def is_delivered(self, key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT delivered_at FROM proactive_interventions WHERE intervention_key=?",
                (key,),
            ).fetchone()
            return bool(row and row["delivered_at"] is not None)


class PostconditionVerifier:
    """Independent postcondition verifier—verifies actual file changes, command outcomes,
    and distinguishes message submission from confirmed delivery.
    """

    @staticmethod
    def verify_file_change(
        path: Path | str,
        *,
        prev_sha256: Optional[str] = None,
        expected_sha256: Optional[str] = None,
        min_bytes: int = 1,
    ) -> tuple[bool, str]:
        p = Path(path)
        if not p.is_file():
            return False, f"missing_file:{p}"
        data = p.read_bytes()
        if len(data) < min_bytes:
            return False, f"empty_or_small_file:{len(data)}"
        actual = hashlib.sha256(data).hexdigest()
        if expected_sha256 and actual != expected_sha256:
            return False, f"hash_mismatch:{actual}"
        if prev_sha256 and actual == prev_sha256:
            return False, "file_unchanged"
        return True, f"verified_file:{len(data)}_bytes:{actual[:12]}"

    @staticmethod
    def verify_command(
        returncode: int,
        stdout: str = "",
        expected_substring: str = "",
        check_fn: Optional[Callable[[str], bool]] = None,
    ) -> tuple[bool, str]:
        if returncode != 0:
            return False, f"nonzero_exit:{returncode}"
        if expected_substring and expected_substring not in (stdout or ""):
            return False, f"missing_output:{expected_substring}"
        if check_fn is not None and not check_fn(stdout or ""):
            return False, "custom_postcondition_failed"
        return True, "verified_command_ok"

    @staticmethod
    def verify_message_delivery(
        provider_message_id: Optional[str],
        state: str,
        *,
        require_delivered: bool = False,
    ) -> tuple[bool, str]:
        if not provider_message_id:
            return False, f"missing_provider_id:{state}"
        if require_delivered:
            if state == "DELIVERED":
                return True, f"verified_delivered:{provider_message_id}"
            return False, f"not_delivered_yet:{state}"
        if state in {"SUBMITTED", "DELIVERED"}:
            return True, f"verified_{state.lower()}:{provider_message_id}"
        return False, f"unverified_message_state:{state}"

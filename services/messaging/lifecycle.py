from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from core.event_bus import bus
from core.runtime_paths import get_memory_dir


class MessageState(str, Enum):
    RECEIVED = "RECEIVED"
    PENDING = "PENDING"
    GENERATING = "GENERATING"
    DRAFT = "DRAFT"
    AUTHORIZED = "AUTHORIZED"
    SENDING = "SENDING"
    SUBMITTED = "SUBMITTED"
    DELIVERED = "DELIVERED"
    INTENTIONALLY_SILENT = "INTENTIONALLY_SILENT"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"


TERMINAL_STATES = {
    MessageState.DELIVERED.value,
    MessageState.INTENTIONALLY_SILENT.value,
    MessageState.CANCELLED.value,
}

_VALID_TRANSITIONS: dict[str, set[str]] = {
    MessageState.RECEIVED.value: {MessageState.PENDING.value, MessageState.INTENTIONALLY_SILENT.value, MessageState.CANCELLED.value},
    MessageState.PENDING.value: {MessageState.GENERATING.value, MessageState.INTENTIONALLY_SILENT.value, MessageState.CANCELLED.value},
    MessageState.GENERATING.value: {
        MessageState.DRAFT.value,
        MessageState.AUTHORIZED.value,
        MessageState.INTENTIONALLY_SILENT.value,
        MessageState.CANCELLED.value,
        MessageState.PENDING.value,
    },
    MessageState.DRAFT.value: {MessageState.AUTHORIZED.value, MessageState.CANCELLED.value},
    MessageState.AUTHORIZED.value: {MessageState.SENDING.value, MessageState.CANCELLED.value},
    MessageState.SENDING.value: {
        MessageState.SUBMITTED.value,
        MessageState.DELIVERED.value,
        MessageState.DELIVERY_UNKNOWN.value,
        MessageState.FAILED.value,
    },
    MessageState.SUBMITTED.value: {MessageState.DELIVERED.value},
    MessageState.DELIVERY_UNKNOWN.value: {MessageState.SUBMITTED.value, MessageState.DELIVERED.value, MessageState.FAILED.value},
    MessageState.FAILED.value: {MessageState.SENDING.value, MessageState.CANCELLED.value},
    MessageState.DELIVERED.value: set(),
    MessageState.INTENTIONALLY_SILENT.value: set(),
    MessageState.CANCELLED.value: set(),
}


@dataclass(frozen=True)
class PlatformIdentity:
    platform: str
    account_id: str
    conversation_id: str
    contact_id: str
    message_id: str

    def conversation_key(self) -> ConversationKey:
        return ConversationKey(
            platform=self.platform,
            account_id=self.account_id,
            conversation_id=self.conversation_id,
        )


@dataclass(frozen=True)
class ConversationKey:
    platform: str
    account_id: str
    conversation_id: str


@dataclass
class RateLimitPolicy:
    max_sends_per_minute: int = 12
    min_interval_seconds: float = 1.0


DEFAULT_RATE_LIMITS: dict[str, RateLimitPolicy] = {
    "whatsapp": RateLimitPolicy(max_sends_per_minute=15, min_interval_seconds=0.8),
    "instagram": RateLimitPolicy(max_sends_per_minute=10, min_interval_seconds=1.5),
    "tiktok": RateLimitPolicy(max_sends_per_minute=8, min_interval_seconds=2.0),
    "telegram": RateLimitPolicy(max_sends_per_minute=20, min_interval_seconds=0.5),
}


class MessagingCoordinator:
    """Authoritative SQLite-backed lifecycle coordinator for social messaging.

    Requires mandatory fenced leases for generation/decision/dispatch, enforces
    retry budgets & deadlines, and preserves DELIVERY_UNKNOWN until authoritative evidence.
    """

    def __init__(self, db_path: Path | str | None = None) -> None:
        if db_path is None:
            db_path = get_memory_dir() / "messaging_lifecycle.db"
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS msg_conversations (
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    mode TEXT NOT NULL DEFAULT 'manual',
                    last_owner_takeover_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (platform, account_id, conversation_id)
                );

                CREATE TABLE IF NOT EXISTS msg_lifecycle (
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    contact_id TEXT NOT NULL,
                    direction TEXT NOT NULL DEFAULT 'incoming',
                    text TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    revision_at_ingest INTEGER NOT NULL DEFAULT 0,
                    provider_message_id TEXT,
                    draft_text TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    next_retry_at REAL,
                    retry_deadline_at REAL,
                    last_error TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (platform, account_id, message_id)
                );

                CREATE INDEX IF NOT EXISTS idx_msg_lifecycle_conv_state
                    ON msg_lifecycle (platform, account_id, conversation_id, state);

                CREATE INDEX IF NOT EXISTS idx_msg_lifecycle_provider_id
                    ON msg_lifecycle (platform, account_id, provider_message_id);

                CREATE TABLE IF NOT EXISTS msg_leases (
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    fence_token INTEGER NOT NULL DEFAULT 1,
                    expires_at REAL NOT NULL,
                    acquired_at REAL NOT NULL,
                    PRIMARY KEY (platform, account_id, conversation_id)
                );

                CREATE TABLE IF NOT EXISTS msg_alerts (
                    alert_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    notify_owner INTEGER NOT NULL DEFAULT 0,
                    accepted_locally INTEGER NOT NULL DEFAULT 0,
                    delivered_at REAL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS msg_send_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    sent_at REAL NOT NULL
                );
                """
            )
            cols_leases = {r["name"] for r in self._conn.execute("PRAGMA table_info(msg_leases)").fetchall()}
            if "fence_token" not in cols_leases:
                self._conn.execute("ALTER TABLE msg_leases ADD COLUMN fence_token INTEGER NOT NULL DEFAULT 1")
            cols_lc = {r["name"] for r in self._conn.execute("PRAGMA table_info(msg_lifecycle)").fetchall()}
            if "retry_deadline_at" not in cols_lc:
                self._conn.execute("ALTER TABLE msg_lifecycle ADD COLUMN retry_deadline_at REAL")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _commit(self) -> None:
        self._conn.execute("COMMIT")

    def _rollback(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _can_transition(self, current: str, target: str) -> bool:
        return target in _VALID_TRANSITIONS.get(current, set())

    def _ensure_conversation(self, platform: str, account_id: str, conversation_id: str, now: float) -> int:
        row = self._conn.execute(
            "SELECT revision FROM msg_conversations WHERE platform=? AND account_id=? AND conversation_id=?",
            (platform, account_id, conversation_id),
        ).fetchone()
        if row is not None:
            return int(row["revision"])
        self._conn.execute(
            """
            INSERT INTO msg_conversations (platform, account_id, conversation_id, revision, mode, last_owner_takeover_at, updated_at)
            VALUES (?, ?, ?, 0, 'manual', 0, ?)
            """,
            (platform, account_id, conversation_id, now),
        )
        return 0

    def get_revision(self, platform: str, account_id: str, conversation_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT revision FROM msg_conversations WHERE platform=? AND account_id=? AND conversation_id=?",
                (platform, account_id, conversation_id),
            ).fetchone()
            return int(row["revision"]) if row else 0

    def set_mode(self, platform: str, account_id: str, conversation_id: str, mode: str) -> int:
        now = time.time()
        with self._lock:
            self._begin()
            try:
                rev = self._ensure_conversation(platform, account_id, conversation_id, now) + 1
                self._conn.execute(
                    """
                    UPDATE msg_conversations SET mode=?, revision=?, updated_at=?
                    WHERE platform=? AND account_id=? AND conversation_id=?
                    """,
                    (mode, rev, now, platform, account_id, conversation_id),
                )
                self._commit()
                return rev
            except Exception:
                self._rollback()
                raise

    def get_mode(self, platform: str, account_id: str, conversation_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT mode FROM msg_conversations WHERE platform=? AND account_id=? AND conversation_id=?",
                (platform, account_id, conversation_id),
            ).fetchone()
            return str(row["mode"]) if row else "manual"

    def ingest_message(
        self,
        identity: PlatformIdentity,
        *,
        direction: str = "incoming",
        text: str = "",
        historical: bool = False,
        retry_ttl_seconds: float = 3600.0,
        metadata: Optional[dict[str, Any]] = None,
    ) -> tuple[bool, int]:
        """Idempotently ingest a message. Duplicate webhooks and historical events are suppressed."""
        now = time.time()
        with self._lock:
            self._begin()
            try:
                existing = self._conn.execute(
                    "SELECT state FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                    (identity.platform, identity.account_id, identity.message_id),
                ).fetchone()
                if existing is not None:
                    row = self._conn.execute(
                        "SELECT revision FROM msg_conversations WHERE platform=? AND account_id=? AND conversation_id=?",
                        (identity.platform, identity.account_id, identity.conversation_id),
                    ).fetchone()
                    self._commit()
                    return False, (int(row["revision"]) if row else 0)

                rev = self._ensure_conversation(identity.platform, identity.account_id, identity.conversation_id, now) + 1
                self._conn.execute(
                    """
                    UPDATE msg_conversations SET revision=?, updated_at=?
                    WHERE platform=? AND account_id=? AND conversation_id=?
                    """,
                    (rev, now, identity.platform, identity.account_id, identity.conversation_id),
                )
                initial_state = (
                    MessageState.INTENTIONALLY_SILENT.value
                    if (historical or direction == "outgoing")
                    else MessageState.PENDING.value
                )
                self._conn.execute(
                    """
                    INSERT INTO msg_lifecycle (
                        platform, account_id, message_id, conversation_id, contact_id,
                        direction, text, state, revision_at_ingest, retry_deadline_at,
                        metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        identity.platform,
                        identity.account_id,
                        identity.message_id,
                        identity.conversation_id,
                        identity.contact_id,
                        direction,
                        text,
                        initial_state,
                        rev,
                        now + max(60.0, retry_ttl_seconds),
                        json.dumps(metadata or {}),
                        now,
                        now,
                    ),
                )
                self._commit()
                return True, rev
            except Exception:
                self._rollback()
                raise

    def get_message(self, platform: str, account_id: str, message_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                (platform, account_id, message_id),
            ).fetchone()
            return dict(row) if row else None

    def acquire_lease(
        self,
        platform: str,
        account_id: str,
        conversation_id: str,
        owner_id: str,
        ttl_seconds: float = 30.0,
    ) -> Optional[int]:
        """Atomically acquire or renew a fenced lease across processes. Returns fence_token or None."""
        if not owner_id:
            return None
        now = time.time()
        expires = now + max(1.0, ttl_seconds)
        with self._lock:
            self._begin()
            try:
                row = self._conn.execute(
                    "SELECT owner_id, fence_token, expires_at FROM msg_leases WHERE platform=? AND account_id=? AND conversation_id=?",
                    (platform, account_id, conversation_id),
                ).fetchone()
                if row is not None and row["owner_id"] != owner_id and float(row["expires_at"]) > now:
                    self._commit()
                    return None
                new_token = (int(row["fence_token"]) + 1) if row is not None else 1
                self._conn.execute(
                    """
                    INSERT INTO msg_leases (platform, account_id, conversation_id, owner_id, fence_token, expires_at, acquired_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform, account_id, conversation_id)
                    DO UPDATE SET owner_id=excluded.owner_id, fence_token=excluded.fence_token,
                                  expires_at=excluded.expires_at, acquired_at=excluded.acquired_at
                    """,
                    (platform, account_id, conversation_id, owner_id, new_token, expires, now),
                )
                self._commit()
                return new_token
            except Exception:
                self._rollback()
                raise

    def _verify_lease_locked(
        self,
        platform: str,
        account_id: str,
        conversation_id: str,
        owner_id: str,
        fence_token: int,
        now: Optional[float] = None,
    ) -> bool:
        if not owner_id or not isinstance(fence_token, int) or fence_token <= 0:
            return False
        ts = now if now is not None else time.time()
        row = self._conn.execute(
            "SELECT owner_id, fence_token, expires_at FROM msg_leases WHERE platform=? AND account_id=? AND conversation_id=?",
            (platform, account_id, conversation_id),
        ).fetchone()
        return bool(
            row is not None
            and row["owner_id"] == owner_id
            and int(row["fence_token"]) == fence_token
            and float(row["expires_at"]) > ts
        )

    def verify_lease(
        self,
        platform: str,
        account_id: str,
        conversation_id: str,
        owner_id: str,
        fence_token: int,
    ) -> bool:
        with self._lock:
            return self._verify_lease_locked(platform, account_id, conversation_id, owner_id, fence_token)

    def release_lease(self, platform: str, account_id: str, conversation_id: str, owner_id: str, fence_token: int) -> None:
        with self._lock:
            self._begin()
            try:
                self._conn.execute(
                    "UPDATE msg_leases SET expires_at=0, owner_id='' WHERE platform=? AND account_id=? AND conversation_id=? AND owner_id=? AND fence_token=?",
                    (platform, account_id, conversation_id, owner_id, fence_token),
                )
                self._commit()
            except Exception:
                self._rollback()
                raise

    def begin_generation(
        self,
        platform: str,
        account_id: str,
        message_id: str,
        expected_revision: int,
        *,
        lease_owner: str,
        fence_token: int,
    ) -> bool:
        """Mandatory fenced-lease generation entry."""
        now = time.time()
        with self._lock:
            self._begin()
            try:
                row = self._conn.execute(
                    "SELECT conversation_id, state FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                    (platform, account_id, message_id),
                ).fetchone()
                if not row or not self._can_transition(row["state"], MessageState.GENERATING.value):
                    self._commit()
                    return False
                if not self._verify_lease_locked(platform, account_id, row["conversation_id"], lease_owner, fence_token, now):
                    self._commit()
                    return False
                conv_row = self._conn.execute(
                    "SELECT revision FROM msg_conversations WHERE platform=? AND account_id=? AND conversation_id=?",
                    (platform, account_id, row["conversation_id"]),
                ).fetchone()
                if not conv_row or int(conv_row["revision"]) != expected_revision:
                    self._commit()
                    return False
                self._conn.execute(
                    "UPDATE msg_lifecycle SET state=?, updated_at=? WHERE platform=? AND account_id=? AND message_id=? AND state=?",
                    (MessageState.GENERATING.value, now, platform, account_id, message_id, row["state"]),
                )
                self._commit()
                return True
            except Exception:
                self._rollback()
                raise

    def record_decision(
        self,
        platform: str,
        account_id: str,
        message_id: str,
        *,
        expected_revision: int,
        lease_owner: str,
        fence_token: int,
        should_reply: bool,
        reply_text: str = "",
        draft_only: bool = False,
    ) -> MessageState:
        """Mandatory fenced-lease decision recording."""
        now = time.time()
        with self._lock:
            self._begin()
            try:
                row = self._conn.execute(
                    "SELECT conversation_id, state FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                    (platform, account_id, message_id),
                ).fetchone()
                if not row:
                    self._commit()
                    return MessageState.CANCELLED
                if row["state"] in TERMINAL_STATES:
                    self._commit()
                    return MessageState(row["state"])
                if not self._verify_lease_locked(platform, account_id, row["conversation_id"], lease_owner, fence_token, now):
                    self._commit()
                    return MessageState(row["state"])

                conv_row = self._conn.execute(
                    "SELECT revision FROM msg_conversations WHERE platform=? AND account_id=? AND conversation_id=?",
                    (platform, account_id, row["conversation_id"]),
                ).fetchone()
                if not conv_row or int(conv_row["revision"]) != expected_revision:
                    if self._can_transition(row["state"], MessageState.CANCELLED.value):
                        self._conn.execute(
                            "UPDATE msg_lifecycle SET state=?, updated_at=? WHERE platform=? AND account_id=? AND message_id=?",
                            (MessageState.CANCELLED.value, now, platform, account_id, message_id),
                        )
                    self._commit()
                    return MessageState.CANCELLED

                if not should_reply or not reply_text.strip():
                    new_state = MessageState.INTENTIONALLY_SILENT
                elif draft_only:
                    new_state = MessageState.DRAFT
                else:
                    new_state = MessageState.AUTHORIZED

                if not self._can_transition(row["state"], new_state.value):
                    self._commit()
                    return MessageState(row["state"])

                self._conn.execute(
                    """
                    UPDATE msg_lifecycle SET state=?, draft_text=?, updated_at=?
                    WHERE platform=? AND account_id=? AND message_id=?
                    """,
                    (new_state.value, reply_text if reply_text else None, now, platform, account_id, message_id),
                )
                self._commit()
                return new_state
            except Exception:
                self._rollback()
                raise

    def begin_send(
        self,
        platform: str,
        account_id: str,
        message_id: str,
        *,
        expected_revision: int,
        lease_owner: str,
        fence_token: int,
        mode_check_fn: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Verify mandatory fenced lease, retry budget/deadline, mode, revision, and rate limit before dispatch."""
        now = time.time()
        with self._lock:
            self._begin()
            try:
                row = self._conn.execute(
                    "SELECT conversation_id, state, retry_count, max_retries, next_retry_at, retry_deadline_at FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                    (platform, account_id, message_id),
                ).fetchone()
                if not row or not self._can_transition(row["state"], MessageState.SENDING.value):
                    self._commit()
                    return False
                if not self._verify_lease_locked(platform, account_id, row["conversation_id"], lease_owner, fence_token, now):
                    self._commit()
                    return False
                if row["retry_deadline_at"] is not None and now > float(row["retry_deadline_at"]):
                    if self._can_transition(row["state"], MessageState.CANCELLED.value):
                        self._conn.execute(
                            "UPDATE msg_lifecycle SET state=?, last_error='retry_deadline_exceeded', updated_at=? WHERE platform=? AND account_id=? AND message_id=?",
                            (MessageState.CANCELLED.value, now, platform, account_id, message_id),
                        )
                    self._commit()
                    return False
                if row["state"] == MessageState.FAILED.value:
                    if int(row["retry_count"]) >= int(row["max_retries"]):
                        self._commit()
                        return False
                    if row["next_retry_at"] is not None and now < float(row["next_retry_at"]):
                        self._commit()
                        return False

                conv = self._conn.execute(
                    "SELECT revision, mode FROM msg_conversations WHERE platform=? AND account_id=? AND conversation_id=?",
                    (platform, account_id, row["conversation_id"]),
                ).fetchone()
                if not conv or int(conv["revision"]) != expected_revision or conv["mode"] != "auto":
                    if self._can_transition(row["state"], MessageState.CANCELLED.value):
                        self._conn.execute(
                            "UPDATE msg_lifecycle SET state=?, updated_at=? WHERE platform=? AND account_id=? AND message_id=?",
                            (MessageState.CANCELLED.value, now, platform, account_id, message_id),
                        )
                    self._commit()
                    return False
                if mode_check_fn is not None and not mode_check_fn():
                    self._conn.execute(
                        "UPDATE msg_lifecycle SET state=?, updated_at=? WHERE platform=? AND account_id=? AND message_id=?",
                        (MessageState.CANCELLED.value, now, platform, account_id, message_id),
                    )
                    self._commit()
                    return False
                if not self.check_rate_limit(platform, account_id, row["conversation_id"]):
                    self._commit()
                    return False

                self._conn.execute(
                    "UPDATE msg_lifecycle SET state=?, updated_at=? WHERE platform=? AND account_id=? AND message_id=?",
                    (MessageState.SENDING.value, now, platform, account_id, message_id),
                )
                self._commit()
                return True
            except Exception:
                self._rollback()
                raise

    def complete_send(
        self,
        platform: str,
        account_id: str,
        message_id: str,
        *,
        outcome: str,
        provider_message_id: Optional[str] = None,
        error: Optional[str] = None,
    ) -> MessageState:
        """Record actual dispatch outcome. Never marks SUBMITTED/DELIVERED without provider_message_id."""
        now = time.time()
        with self._lock:
            self._begin()
            try:
                row = self._conn.execute(
                    "SELECT state, conversation_id, retry_count, max_retries FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                    (platform, account_id, message_id),
                ).fetchone()
                if not row:
                    self._commit()
                    return MessageState.FAILED
                if row["state"] in TERMINAL_STATES:
                    self._commit()
                    return MessageState(row["state"])

                if outcome in {"delivered", "submitted"} and provider_message_id and row["state"] == MessageState.SENDING.value:
                    self._conn.execute("DELETE FROM msg_send_log WHERE sent_at <= ?", (now - 60,))
                    self._conn.execute("INSERT INTO msg_send_log (platform,account_id,conversation_id,sent_at) VALUES(?,?,?,?)",
                                       (platform, account_id, row["conversation_id"], now))
                if outcome == "delivered" and provider_message_id:
                    new_state = MessageState.DELIVERED
                    next_retry = None
                elif outcome == "submitted" and provider_message_id:
                    new_state = MessageState.SUBMITTED
                    next_retry = None
                elif outcome in {"unknown", "timeout", "partial"} or (outcome in {"submitted", "delivered"} and not provider_message_id):
                    new_state = MessageState.DELIVERY_UNKNOWN
                    next_retry = None
                else:
                    retries = int(row["retry_count"]) + 1
                    max_retries = int(row["max_retries"])
                    new_state = MessageState.FAILED
                    backoff = min(60.0, 2.0 ** retries)
                    next_retry = (now + backoff) if retries < max_retries else None
                    self._conn.execute(
                        """
                        UPDATE msg_lifecycle SET state=?, retry_count=?, next_retry_at=?, last_error=?, updated_at=?
                        WHERE platform=? AND account_id=? AND message_id=?
                        """,
                        (new_state.value, retries, next_retry, error or "send_failed", now, platform, account_id, message_id),
                    )
                    self._commit()
                    return new_state

                self._conn.execute(
                    """
                    UPDATE msg_lifecycle SET state=?, provider_message_id=?, next_retry_at=?, last_error=?, updated_at=?
                    WHERE platform=? AND account_id=? AND message_id=?
                    """,
                    (new_state.value, provider_message_id, next_retry, error, now, platform, account_id, message_id),
                )
                self._commit()
                return new_state
            except Exception:
                self._rollback()
                raise

    def reconcile_delivery(
        self,
        platform: str,
        account_id: str,
        message_id: str,
        check_fn: Callable[[], tuple[str, Optional[str]] | Optional[str]],
    ) -> MessageState:
        """Reconcile a DELIVERY_UNKNOWN message atomically.

        Missing provider IDs NEVER count as confirmed non-delivery: preserve DELIVERY_UNKNOWN
        unless check_fn explicitly returns ('confirmed_not_sent', None).
        """
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT state, retry_count, max_retries FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                (platform, account_id, message_id),
            ).fetchone()
            if not row or row["state"] != MessageState.DELIVERY_UNKNOWN.value:
                return MessageState(row["state"]) if row else MessageState.FAILED

        res = check_fn()
        if isinstance(res, tuple):
            status_tag, provider_id = res[0], res[1]
        elif res:
            status_tag, provider_id = "submitted", res
        else:
            status_tag, provider_id = "unknown", None

        with self._lock:
            self._begin()
            try:
                cur_row = self._conn.execute(
                    "SELECT state, retry_count, max_retries FROM msg_lifecycle WHERE platform=? AND account_id=? AND message_id=?",
                    (platform, account_id, message_id),
                ).fetchone()
                if not cur_row or cur_row["state"] != MessageState.DELIVERY_UNKNOWN.value:
                    self._commit()
                    return MessageState(cur_row["state"]) if cur_row else MessageState.FAILED

                if provider_id:
                    target = MessageState.DELIVERED if status_tag == "delivered" else MessageState.SUBMITTED
                    self._conn.execute(
                        "UPDATE msg_lifecycle SET state=?, provider_message_id=?, updated_at=? WHERE platform=? AND account_id=? AND message_id=? AND state=?",
                        (target.value, provider_id, now, platform, account_id, message_id, MessageState.DELIVERY_UNKNOWN.value),
                    )
                    self._commit()
                    return target

                if status_tag == "confirmed_not_sent":
                    retries = int(cur_row["retry_count"]) + 1
                    backoff = min(60.0, 2.0 ** retries)
                    next_retry = (now + backoff) if retries < int(cur_row["max_retries"]) else None
                    self._conn.execute(
                        """
                        UPDATE msg_lifecycle SET state=?, retry_count=?, next_retry_at=?, updated_at=?
                        WHERE platform=? AND account_id=? AND message_id=? AND state=?
                        """,
                        (MessageState.FAILED.value, retries, next_retry, now, platform, account_id, message_id, MessageState.DELIVERY_UNKNOWN.value),
                    )
                    self._commit()
                    return MessageState.FAILED

                # Preserve DELIVERY_UNKNOWN until authoritative evidence exists
                self._commit()
                return MessageState.DELIVERY_UNKNOWN
            except Exception:
                self._rollback()
                raise

    def confirm_delivery_receipt(self, platform: str, account_id: str, provider_message_id: str) -> bool:
        now = time.time()
        with self._lock:
            self._begin()
            try:
                cur = self._conn.execute(
                    """
                    UPDATE msg_lifecycle SET state=?, updated_at=?
                    WHERE platform=? AND account_id=? AND provider_message_id=? AND state=?
                    """,
                    (
                        MessageState.DELIVERED.value,
                        now,
                        platform,
                        account_id,
                        provider_message_id,
                        MessageState.SUBMITTED.value,
                    ),
                )
                self._commit()
                return cur.rowcount > 0
            except Exception:
                self._rollback()
                raise

    def mark_owner_takeover(self, platform: str, account_id: str, conversation_id: str) -> int:
        now = time.time()
        with self._lock:
            self._begin()
            try:
                rev = self._ensure_conversation(platform, account_id, conversation_id, now) + 1
                self._conn.execute(
                    """
                    UPDATE msg_conversations SET revision=?, last_owner_takeover_at=?, updated_at=?
                    WHERE platform=? AND account_id=? AND conversation_id=?
                    """,
                    (rev, now, now, platform, account_id, conversation_id),
                )
                self._conn.execute(
                    """
                    UPDATE msg_lifecycle SET state=?, updated_at=?
                    WHERE platform=? AND account_id=? AND conversation_id=?
                      AND state IN (?, ?, ?)
                    """,
                    (
                        MessageState.CANCELLED.value,
                        now,
                        platform,
                        account_id,
                        conversation_id,
                        MessageState.GENERATING.value,
                        MessageState.DRAFT.value,
                        MessageState.AUTHORIZED.value,
                    ),
                )
                self._commit()
                return rev
            except Exception:
                self._rollback()
                raise

    def recover_on_restart(self) -> dict[str, int]:
        now = time.time()
        with self._lock:
            self._begin()
            try:
                gen_cur = self._conn.execute(
                    "UPDATE msg_lifecycle SET state=?, updated_at=? WHERE state=?",
                    (MessageState.PENDING.value, now, MessageState.GENERATING.value),
                )
                send_cur = self._conn.execute(
                    "UPDATE msg_lifecycle SET state=?, updated_at=? WHERE state=?",
                    (MessageState.DELIVERY_UNKNOWN.value, now, MessageState.SENDING.value),
                )
                self._commit()
                return {
                    "requeued_generating": gen_cur.rowcount,
                    "uncertain_sending": send_cur.rowcount,
                }
            except Exception:
                self._rollback()
                raise

    def check_rate_limit(self, platform: str, account_id: str, conversation_id: str) -> bool:
        policy = DEFAULT_RATE_LIMITS.get(platform, RateLimitPolicy())
        now = time.time()
        with self._lock:
            recent = self._conn.execute(
                """
                SELECT sent_at FROM msg_send_log
                WHERE platform=? AND account_id=? AND conversation_id=? AND sent_at > ?
                ORDER BY sent_at DESC
                """,
                (platform, account_id, conversation_id, now - 60.0),
            ).fetchall()
            if len(recent) >= policy.max_sends_per_minute:
                return False
            if recent and (now - float(recent[0]["sent_at"])) < policy.min_interval_seconds:
                return False
            return True

    def record_alert(
        self,
        alert_id: str,
        identity: PlatformIdentity,
        *,
        score: int,
        category: str,
        reason: str,
        notify_owner: bool = False,
    ) -> bool:
        now = time.time()
        with self._lock:
            self._begin()
            try:
                existing = self._conn.execute(
                    "SELECT alert_id FROM msg_alerts WHERE alert_id=?",
                    (alert_id,),
                ).fetchone()
                if existing is not None:
                    self._commit()
                    return False
                self._conn.execute(
                    """
                    INSERT INTO msg_alerts (
                        alert_id, platform, account_id, conversation_id, message_id,
                        score, category, reason, notify_owner, accepted_locally, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        alert_id,
                        identity.platform,
                        identity.account_id,
                        identity.conversation_id,
                        identity.message_id,
                        int(score),
                        category,
                        reason[:300],
                        1 if notify_owner else 0,
                        now,
                    ),
                )
                self._commit()
            except Exception:
                self._rollback()
                raise
            bus.publish(
                "messaging.alert.created",
                alert_id=alert_id,
                platform=identity.platform,
                account_id=identity.account_id,
                conversation_id=identity.conversation_id,
                message_id=identity.message_id,
                score=int(score),
                category=category,
                reason=reason[:300],
                notify_owner=notify_owner,
            )
            return True

    def mark_alert_delivered(self, alert_id: str) -> bool:
        now = time.time()
        with self._lock:
            self._begin()
            try:
                cur = self._conn.execute(
                    "UPDATE msg_alerts SET delivered_at=? WHERE alert_id=? AND accepted_locally=1",
                    (now, alert_id),
                )
                self._commit()
                return cur.rowcount > 0
            except Exception:
                self._rollback()
                raise


_global_coordinator: Optional[MessagingCoordinator] = None


def get_messaging_coordinator() -> MessagingCoordinator:
    global _global_coordinator
    if _global_coordinator is None:
        _global_coordinator = MessagingCoordinator()
    return _global_coordinator

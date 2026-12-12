"""SQLite store for Instagram conversations, contacts, and delivery idempotency.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from services.instagram.models import InstagramContact, InstagramMessage

MODES = {"auto", "manual", "paused"}


class InstagramStore:
    def __init__(self, path: Path | str = ":memory:") -> None:
        if str(path) != ":memory:":
            resolved = Path(path).resolve()
            try:
                resolved.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            self.path = str(resolved)
        else:
            self.path = ":memory:"
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self.lock, self.db:
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS ig_contacts (
                contact_id TEXT PRIMARY KEY,
                username TEXT DEFAULT '',
                name TEXT DEFAULT '',
                profile_pic TEXT DEFAULT '',
                saved_name TEXT DEFAULT '',
                relationship TEXT DEFAULT '',
                emotional_tone TEXT DEFAULT '',
                aliases_json TEXT DEFAULT '[]',
                notes TEXT DEFAULT '',
                first_seen_at REAL,
                last_seen_at REAL
            );

            CREATE TABLE IF NOT EXISTS ig_chats (
                chat_id TEXT PRIMARY KEY,
                username TEXT DEFAULT '',
                mode TEXT DEFAULT 'auto',
                unread_count INTEGER DEFAULT 0,
                read_through REAL DEFAULT 0,
                last_message_at REAL,
                created_at REAL
            );

            CREATE TABLE IF NOT EXISTS ig_messages (
                message_id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL,
                sender_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL,
                direction TEXT NOT NULL,
                text TEXT DEFAULT '',
                timestamp REAL,
                handled INTEGER DEFAULT 0,
                reply_to_id TEXT,
                ai_generated INTEGER DEFAULT 0,
                raw_payload TEXT DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_ig_messages_chat_time ON ig_messages(chat_id, timestamp);

            CREATE TABLE IF NOT EXISTS ig_alerts (
                alert_id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL,
                message_id TEXT UNIQUE,
                reason TEXT DEFAULT '',
                created_at REAL,
                delivered_at REAL,
                acknowledged_at REAL
            );

            CREATE TABLE IF NOT EXISTS ig_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            """)

            # Dynamic migration for contacts table
            existing_cols = {r[1] for r in self.db.execute("PRAGMA table_info(ig_contacts)").fetchall()}
            for col, decl in [
                ("saved_name", "TEXT DEFAULT ''"),
                ("relationship", "TEXT DEFAULT ''"),
                ("emotional_tone", "TEXT DEFAULT ''"),
                ("aliases_json", "TEXT DEFAULT '[]'"),
            ]:
                if col not in existing_cols:
                    self.db.execute(f"ALTER TABLE ig_contacts ADD COLUMN {col} {decl}")

            # Dynamic migration for chats table (read_through watermark)
            chat_cols = {r[1] for r in self.db.execute("PRAGMA table_info(ig_chats)").fetchall()}
            if "read_through" not in chat_cols:
                self.db.execute("ALTER TABLE ig_chats ADD COLUMN read_through REAL DEFAULT 0")

    def close(self) -> None:
        with self.lock:
            if self.db:
                self.db.close()
                self.db = None

    def is_duplicate(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self.lock:
            row = self.db.execute(
                "SELECT 1 FROM ig_messages WHERE message_id = ?", (message_id,)
            ).fetchone()
            return row is not None

    def save_message(self, message: InstagramMessage) -> bool:
        """Save a message. Returns True if inserted, False if already exists (deduplicated)."""
        with self.lock, self.db:
            if self.is_duplicate(message.message_id):
                return False

            now = time.time()
            ts = message.timestamp or now

            # Query existing chat read_through
            chat_row = self.db.execute("SELECT read_through FROM ig_chats WHERE chat_id = ?", (message.chat_id,)).fetchone()
            read_through = float(chat_row["read_through"]) if (chat_row and chat_row["read_through"]) else 0.0
            is_new_unseen = (message.direction == "incoming" and ts > read_through)

            # Ensure chat entry exists
            if message.direction == "outgoing":
                self.db.execute(
                    """
                    INSERT INTO ig_chats (chat_id, mode, unread_count, read_through, last_message_at, created_at)
                    VALUES (?, 'auto', 0, ?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        last_message_at = MAX(COALESCE(last_message_at, 0), ?),
                        unread_count = 0,
                        read_through = MAX(COALESCE(read_through, 0), ?)
                    """,
                    (message.chat_id, ts, ts, now, ts, ts),
                )
            else:
                self.db.execute(
                    """
                    INSERT INTO ig_chats (chat_id, mode, unread_count, read_through, last_message_at, created_at)
                    VALUES (?, 'auto', ?, 0, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        last_message_at = MAX(COALESCE(last_message_at, 0), ?),
                        unread_count = CASE WHEN ? THEN unread_count + 1 ELSE unread_count END
                    """,
                    (message.chat_id, 1 if is_new_unseen else 0, ts, now, ts, 1 if is_new_unseen else 0),
                )

            # Ensure contact entry exists
            self.db.execute(
                """
                INSERT INTO ig_contacts (contact_id, first_seen_at, last_seen_at)
                VALUES (?, ?, ?)
                ON CONFLICT(contact_id) DO UPDATE SET last_seen_at = ?
                """,
                (message.sender_id, now, now, now),
            )

            # Insert message
            payload_json = json.dumps(message.raw_payload or {})
            self.db.execute(
                """
                INSERT INTO ig_messages (
                    message_id, chat_id, sender_id, recipient_id, direction,
                    text, timestamp, handled, reply_to_id, ai_generated, raw_payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.message_id,
                    message.chat_id,
                    message.sender_id,
                    message.recipient_id,
                    message.direction,
                    message.text,
                    ts,
                    1 if message.handled else 0,
                    message.reply_to_id,
                    1 if message.ai_generated else 0,
                    payload_json,
                ),
            )
            return True

    def mark_handled(self, message_id: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE ig_messages SET handled = 1 WHERE message_id = ?",
                (message_id,),
            )

    def mark_chat_read(self, chat_id: str, timestamp: Optional[float] = None) -> None:
        now = timestamp or time.time()
        with self.lock, self.db:
            self.db.execute(
                """
                UPDATE ig_chats
                SET unread_count = 0,
                    read_through = MAX(COALESCE(read_through, 0), ?, COALESCE(last_message_at, 0))
                WHERE chat_id = ?
                """,
                (now, chat_id),
            )

    def mark_all_read(self, timestamp: Optional[float] = None) -> int:
        now = timestamp or time.time()
        with self.lock, self.db:
            cur = self.db.execute(
                """
                UPDATE ig_chats
                SET unread_count = 0,
                    read_through = MAX(COALESCE(read_through, 0), ?, COALESCE(last_message_at, 0))
                """,
                (now,),
            )
            return cur.rowcount

    def get_unseen_chats(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Get chats that have truly unseen messages (arrived after read_through and contact spoke last)."""
        with self.lock:
            rows = self.db.execute(
                """
                SELECT c.*,
                       k.username,
                       k.name,
                       COALESCE(NULLIF(k.saved_name, ''), NULLIF(k.name, ''), NULLIF(k.username, ''), c.chat_id) AS contact_label,
                       (SELECT text FROM ig_messages m
                        WHERE m.chat_id = c.chat_id AND m.direction = 'incoming' AND m.timestamp > c.read_through
                        ORDER BY timestamp DESC LIMIT 1) AS latest_unread_text,
                       (SELECT timestamp FROM ig_messages m
                        WHERE m.chat_id = c.chat_id AND m.direction = 'incoming' AND m.timestamp > c.read_through
                        ORDER BY timestamp DESC LIMIT 1) AS latest_unread_timestamp
                FROM ig_chats c
                LEFT JOIN ig_contacts k ON c.chat_id = k.contact_id
                WHERE c.unread_count > 0
                  AND (SELECT direction FROM ig_messages m2 WHERE m2.chat_id = c.chat_id ORDER BY timestamp DESC, rowid DESC LIMIT 1) = 'incoming'
                ORDER BY c.last_message_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_last_message(self, chat_id: str) -> Optional[Dict[str, Any]]:
        """Get the single most recent message in the chat."""
        with self.lock:
            row = self.db.execute(
                """
                SELECT * FROM ig_messages
                WHERE chat_id = ?
                ORDER BY timestamp DESC, rowid DESC LIMIT 1
                """,
                (chat_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_seen_unreplied_chats(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Get chats where messages were already seen by Sajan, but the contact spoke last and is awaiting reply."""
        with self.lock:
            rows = self.db.execute(
                """
                SELECT c.*,
                       k.username,
                       k.name,
                       COALESCE(NULLIF(k.saved_name, ''), NULLIF(k.name, ''), NULLIF(k.username, ''), c.chat_id) AS contact_label,
                       m.text AS latest_incoming_text,
                       m.timestamp AS latest_incoming_timestamp
                FROM ig_chats c
                LEFT JOIN ig_contacts k ON c.chat_id = k.contact_id
                JOIN ig_messages m ON m.chat_id = c.chat_id AND m.timestamp = c.last_message_at
                WHERE c.unread_count = 0
                  AND m.direction = 'incoming'
                ORDER BY c.last_message_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def set_chat_mode(self, chat_id: str, mode: str) -> None:
        mode = mode.lower().strip()
        if mode not in MODES:
            raise ValueError(f"Invalid chat mode '{mode}'. Must be one of {MODES}")
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO ig_chats (chat_id, mode, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET mode = ?
                """,
                (chat_id, mode, time.time(), mode),
            )

    def get_chat(self, chat_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM ig_chats WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_chats(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                """
                SELECT c.*, k.username, k.name
                FROM ig_chats c
                LEFT JOIN ig_contacts k ON c.chat_id = k.contact_id
                ORDER BY c.last_message_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_conversation(self, chat_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                """
                SELECT * FROM ig_messages
                WHERE chat_id = ?
                ORDER BY timestamp DESC LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
            items = [dict(r) for r in rows]
            items.reverse()
            return items

    def resolve_contact(self, query: str) -> str:
        """Resolve a username, @mention, saved name, alias, or contact ID into the canonical contact ID."""
        cleaned = str(query or "").strip()
        if not cleaned:
            return ""
        if cleaned.startswith("@"):
            cleaned = cleaned[1:].strip()
        lower_q = cleaned.lower()

        with self.lock:
            # 1. Exact contact_id match in contacts or chats
            row = self.db.execute("SELECT contact_id FROM ig_contacts WHERE contact_id = ?", (cleaned,)).fetchone()
            if row:
                return row["contact_id"]
            chat_row = self.db.execute("SELECT chat_id FROM ig_chats WHERE chat_id = ?", (cleaned,)).fetchone()
            if chat_row:
                return chat_row["chat_id"]

            # 2. Match username (case-insensitive)
            row = self.db.execute("SELECT contact_id FROM ig_contacts WHERE LOWER(username) = ?", (lower_q,)).fetchone()
            if row:
                return row["contact_id"]

            # 3. Match saved_name or name
            row = self.db.execute(
                "SELECT contact_id FROM ig_contacts WHERE LOWER(saved_name) = ? OR LOWER(name) = ?",
                (lower_q, lower_q),
            ).fetchone()
            if row:
                return row["contact_id"]

            # 4. Search aliases
            all_contacts = self.db.execute("SELECT contact_id, aliases_json FROM ig_contacts WHERE aliases_json != '[]'").fetchall()
            for c in all_contacts:
                try:
                    aliases = json.loads(c["aliases_json"] or "[]")
                    if any(str(a).strip().lower() == lower_q for a in aliases):
                        return c["contact_id"]
                except Exception:
                    pass

        # If already an all-numeric IGSID, return it as the canonical contact_id
        if cleaned.isdigit():
            return cleaned

        return ""

    def update_contact(self, contact_id: str, **kwargs) -> Dict[str, Any]:
        with self.lock, self.db:
            now = time.time()
            row = self.db.execute(
                "SELECT * FROM ig_contacts WHERE contact_id = ?", (contact_id,)
            ).fetchone()
            if not row:
                self.db.execute(
                    "INSERT INTO ig_contacts (contact_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
                    (contact_id, now, now),
                )
            for k, v in kwargs.items():
                if k in {
                    "username",
                    "name",
                    "profile_pic",
                    "notes",
                    "saved_name",
                    "relationship",
                    "emotional_tone",
                    "aliases_json",
                }:
                    self.db.execute(
                        f"UPDATE ig_contacts SET {k} = ?, last_seen_at = ? WHERE contact_id = ?",
                        (v, now, contact_id),
                    )
            updated = self.db.execute(
                "SELECT * FROM ig_contacts WHERE contact_id = ?", (contact_id,)
            ).fetchone()
            return dict(updated) if updated else {}

    def get_contact(self, contact_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM ig_contacts WHERE contact_id = ?", (contact_id,)
            ).fetchone()
            return dict(row) if row else None

    def record_alert(self, alert_id: str, chat_id: str, message_id: str, reason: str) -> bool:
        with self.lock, self.db:
            self._ensure_ig_alerts_delivered_col()
            return self.db.execute(
                """
                INSERT OR IGNORE INTO ig_alerts (alert_id, chat_id, message_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (alert_id, chat_id, message_id, reason, time.time()),
            ).rowcount == 1

    def _ensure_ig_alerts_delivered_col(self) -> None:
        cols = {row[1] for row in self.db.execute("PRAGMA table_info(ig_alerts)").fetchall()}
        if "delivered_at" not in cols:
            self.db.execute("ALTER TABLE ig_alerts ADD COLUMN delivered_at REAL")

    def next_pending_alerts(self, limit: int = 5, max_age_seconds: float = 6 * 3600) -> list[dict[str, Any]]:
        with self.lock:
            self._ensure_ig_alerts_delivered_col()
            # Expire stale alerts so ASC-ordered selection cannot starve on
            # undeliverable backlog (mirrors the WhatsApp 6h freshness window).
            self.db.execute(
                "UPDATE ig_alerts SET delivered_at=? WHERE delivered_at IS NULL "
                "AND acknowledged_at IS NULL AND created_at < ?",
                (time.time(), time.time() - max_age_seconds))
            self.db.commit()
            rows = self.db.execute(
                """
                SELECT a.alert_id, a.chat_id, a.message_id, a.reason, a.created_at,
                       m.text, c.username, c.name, c.saved_name
                FROM ig_alerts a
                LEFT JOIN ig_messages m ON m.message_id = a.message_id
                LEFT JOIN ig_contacts c ON c.contact_id = a.chat_id
                WHERE a.delivered_at IS NULL AND a.acknowledged_at IS NULL
                ORDER BY a.created_at ASC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_alerts_delivered(self, alert_ids: list[str]) -> None:
        if not alert_ids:
            return
        now = time.time()
        with self.lock, self.db:
            self._ensure_ig_alerts_delivered_col()
            self.db.executemany(
                "UPDATE ig_alerts SET delivered_at = ? WHERE alert_id = ?",
                [(now, aid) for aid in alert_ids],
            )

    def set_setting(self, key: str, value: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO ig_settings (key, value) VALUES (?, ?)",
                (key, value),
            )

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self.lock:
            row = self.db.execute(
                "SELECT value FROM ig_settings WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

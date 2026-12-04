"""SQLite store for TikTok conversations, contacts, comments, and delivery idempotency.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from services.tiktok.models import TikTokComment, TikTokContact, TikTokMessage

MODES = {"auto", "manual", "paused"}


class TikTokStore:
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
            CREATE TABLE IF NOT EXISTS tiktok_contacts (
                contact_id TEXT PRIMARY KEY,
                username TEXT DEFAULT '',
                display_name TEXT DEFAULT '',
                avatar_url TEXT DEFAULT '',
                saved_name TEXT DEFAULT '',
                relationship TEXT DEFAULT '',
                emotional_tone TEXT DEFAULT '',
                aliases_json TEXT DEFAULT '[]',
                notes TEXT DEFAULT '',
                first_seen_at REAL,
                last_seen_at REAL
            );

            CREATE TABLE IF NOT EXISTS tiktok_chats (
                chat_id TEXT PRIMARY KEY,
                username TEXT DEFAULT '',
                mode TEXT DEFAULT 'auto',
                unread_count INTEGER DEFAULT 0,
                read_through REAL DEFAULT 0,
                last_message_at REAL,
                last_message_preview TEXT DEFAULT '',
                last_message_direction TEXT DEFAULT 'incoming',
                updated_at REAL
            );

            CREATE TABLE IF NOT EXISTS tiktok_messages (
                message_id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL,
                sender_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL,
                text TEXT NOT NULL,
                timestamp REAL NOT NULL,
                direction TEXT NOT NULL,
                attachments_json TEXT DEFAULT '[]',
                handled INTEGER DEFAULT 0,
                ai_generated INTEGER DEFAULT 0,
                reply_to_id TEXT,
                raw_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_tt_msg_chat_time
                ON tiktok_messages (chat_id, timestamp);
            CREATE INDEX IF NOT EXISTS idx_tt_msg_handled
                ON tiktok_messages (handled, direction);

            CREATE TABLE IF NOT EXISTS tiktok_comments (
                comment_id TEXT PRIMARY KEY,
                video_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                username TEXT DEFAULT '',
                text TEXT NOT NULL,
                timestamp REAL NOT NULL,
                parent_comment_id TEXT,
                handled INTEGER DEFAULT 0,
                ai_generated_reply TEXT,
                reply_id TEXT,
                raw_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_tt_cmt_handled
                ON tiktok_comments (handled, timestamp);
            CREATE INDEX IF NOT EXISTS idx_tt_cmt_video
                ON tiktok_comments (video_id, timestamp);
            """)

    def close(self) -> None:
        with self.lock:
            try:
                self.db.close()
            except Exception:
                pass

    # ---------------------------------------------------------
    # Messages & Chats
    # ---------------------------------------------------------
    def save_message(self, msg: TikTokMessage) -> bool:
        """Insert a TikTok message idempotently. Returns True if inserted, False if duplicate."""
        with self.lock, self.db:
            cur = self.db.execute(
                "SELECT 1 FROM tiktok_messages WHERE message_id = ?",
                (msg.message_id,),
            )
            if cur.fetchone():
                return False

            self.db.execute(
                """
                INSERT INTO tiktok_messages (
                    message_id, chat_id, sender_id, recipient_id, text,
                    timestamp, direction, attachments_json, handled, ai_generated,
                    reply_to_id, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg.message_id,
                    msg.chat_id,
                    msg.sender_id,
                    msg.recipient_id,
                    msg.text,
                    msg.timestamp,
                    msg.direction,
                    json.dumps(msg.attachments),
                    1 if msg.handled else 0,
                    1 if msg.ai_generated else 0,
                    msg.reply_to_id,
                    json.dumps(msg.raw_payload) if msg.raw_payload else None,
                ),
            )

            # Update chat
            preview = (msg.text or "").strip()[:80]
            if msg.direction == "incoming":
                self.db.execute(
                    """
                    INSERT INTO tiktok_chats (
                        chat_id, unread_count, last_message_at,
                        last_message_preview, last_message_direction, updated_at
                    ) VALUES (?, 1, ?, ?, 'incoming', ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        unread_count = unread_count + 1,
                        last_message_at = excluded.last_message_at,
                        last_message_preview = excluded.last_message_preview,
                        last_message_direction = 'incoming',
                        updated_at = excluded.updated_at
                    """,
                    (msg.chat_id, msg.timestamp, preview, time.time()),
                )
            else:
                self.db.execute(
                    """
                    INSERT INTO tiktok_chats (
                        chat_id, unread_count, read_through, last_message_at,
                        last_message_preview, last_message_direction, updated_at
                    ) VALUES (?, 0, ?, ?, ?, 'outgoing', ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        unread_count = 0,
                        read_through = MAX(read_through, excluded.read_through),
                        last_message_at = excluded.last_message_at,
                        last_message_preview = excluded.last_message_preview,
                        last_message_direction = 'outgoing',
                        updated_at = excluded.updated_at
                    """,
                    (msg.chat_id, msg.timestamp, msg.timestamp, preview, time.time()),
                )
            return True

    def mark_handled(self, message_id: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE tiktok_messages SET handled = 1 WHERE message_id = ?",
                (message_id,),
            )

    def get_conversation(self, chat_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        with self.lock:
            cur = self.db.execute(
                """
                SELECT message_id, chat_id, sender_id, recipient_id, text,
                       timestamp, direction, handled, ai_generated, reply_to_id
                FROM tiktok_messages
                WHERE chat_id = ?
                ORDER BY timestamp DESC, rowid DESC
                LIMIT ?
                """,
                (chat_id, limit),
            )
            return [dict(r) for r in reversed(cur.fetchall())]

    def get_chat(self, chat_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            cur = self.db.execute(
                "SELECT * FROM tiktok_chats WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None

    def list_chats(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.lock:
            cur = self.db.execute(
                """
                SELECT c.*, k.username AS contact_username, k.display_name, k.saved_name,
                       k.relationship, k.emotional_tone
                FROM tiktok_chats c
                LEFT JOIN tiktok_contacts k ON c.chat_id = k.contact_id
                ORDER BY c.last_message_at DESC NULLS LAST
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]

    def set_chat_mode(self, chat_id: str, mode: str) -> bool:
        mode = mode.lower().strip()
        if mode not in MODES:
            return False
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO tiktok_chats (chat_id, mode, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET mode = ?, updated_at = ?
                """,
                (chat_id, mode, time.time(), mode, time.time()),
            )
            return True

    def mark_chat_read(self, chat_id: str) -> None:
        with self.lock, self.db:
            now = time.time()
            self.db.execute(
                """
                UPDATE tiktok_chats
                SET unread_count = 0, read_through = ?, updated_at = ?
                WHERE chat_id = ?
                """,
                (now, now, chat_id),
            )

    def get_unseen_chats(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.lock:
            cur = self.db.execute(
                """
                SELECT c.*, k.username AS contact_username, k.display_name, k.saved_name
                FROM tiktok_chats c
                LEFT JOIN tiktok_contacts k ON c.chat_id = k.contact_id
                WHERE c.unread_count > 0
                ORDER BY c.last_message_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_seen_unreplied_chats(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.lock:
            cur = self.db.execute(
                """
                SELECT c.*, k.username AS contact_username, k.display_name, k.saved_name
                FROM tiktok_chats c
                LEFT JOIN tiktok_contacts k ON c.chat_id = k.contact_id
                WHERE c.unread_count = 0
                  AND c.last_message_direction = 'incoming'
                ORDER BY c.last_message_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]

    # ---------------------------------------------------------
    # Contacts
    # ---------------------------------------------------------
    def upsert_contact(self, contact: TikTokContact) -> None:
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO tiktok_contacts (
                    contact_id, username, display_name, avatar_url, saved_name,
                    relationship, emotional_tone, notes, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(contact_id) DO UPDATE SET
                    username = CASE WHEN excluded.username != '' THEN excluded.username ELSE username END,
                    display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE display_name END,
                    avatar_url = CASE WHEN excluded.avatar_url != '' THEN excluded.avatar_url ELSE avatar_url END,
                    saved_name = CASE WHEN excluded.saved_name != '' THEN excluded.saved_name ELSE saved_name END,
                    relationship = CASE WHEN excluded.relationship != '' THEN excluded.relationship ELSE relationship END,
                    emotional_tone = CASE WHEN excluded.emotional_tone != '' THEN excluded.emotional_tone ELSE emotional_tone END,
                    notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE notes END,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    contact.contact_id,
                    contact.username,
                    contact.display_name,
                    contact.avatar_url,
                    contact.saved_name,
                    contact.relationship,
                    contact.emotional_tone,
                    contact.notes,
                    contact.first_seen_at,
                    contact.last_seen_at,
                ),
            )

    def get_contact(self, contact_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            cur = self.db.execute(
                "SELECT * FROM tiktok_contacts WHERE contact_id = ?",
                (contact_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None

    def resolve_contact(self, query: str) -> Optional[Dict[str, Any]]:
        q = (query or "").strip().lower().lstrip("@")
        if not q:
            return None
        with self.lock:
            cur = self.db.execute(
                """
                SELECT * FROM tiktok_contacts
                WHERE LOWER(contact_id) = ?
                   OR LOWER(username) = ?
                   OR LOWER(saved_name) = ?
                   OR LOWER(display_name) = ?
                LIMIT 1
                """,
                (q, q, q, q),
            )
            row = cur.fetchone()
            if row:
                return dict(row)
            # Try chat_id directly
            cur = self.db.execute(
                "SELECT * FROM tiktok_chats WHERE LOWER(chat_id) = ?",
                (q,),
            )
            row = cur.fetchone()
            return {"contact_id": row["chat_id"]} if row else None

    # ---------------------------------------------------------
    # Comments
    # ---------------------------------------------------------
    def save_comment(self, comment: TikTokComment) -> bool:
        """Insert a TikTok comment. Returns True if inserted, False if duplicate."""
        with self.lock, self.db:
            cur = self.db.execute(
                "SELECT 1 FROM tiktok_comments WHERE comment_id = ?",
                (comment.comment_id,),
            )
            if cur.fetchone():
                return False

            self.db.execute(
                """
                INSERT INTO tiktok_comments (
                    comment_id, video_id, user_id, username, text,
                    timestamp, parent_comment_id, handled, ai_generated_reply,
                    reply_id, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    comment.comment_id,
                    comment.video_id,
                    comment.user_id,
                    comment.username,
                    comment.text,
                    comment.timestamp,
                    comment.parent_comment_id,
                    1 if comment.handled else 0,
                    comment.ai_generated_reply,
                    comment.reply_id,
                    json.dumps(comment.raw_payload) if comment.raw_payload else None,
                ),
            )
            return True

    def mark_comment_handled(self, comment_id: str, reply_id: Optional[str] = None, ai_reply: Optional[str] = None) -> None:
        with self.lock, self.db:
            self.db.execute(
                """
                UPDATE tiktok_comments
                SET handled = 1, reply_id = COALESCE(?, reply_id), ai_generated_reply = COALESCE(?, ai_generated_reply)
                WHERE comment_id = ?
                """,
                (reply_id, ai_reply, comment_id),
            )

    def get_recent_comments(self, video_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self.lock:
            if video_id:
                cur = self.db.execute(
                    """
                    SELECT * FROM tiktok_comments
                    WHERE video_id = ?
                    ORDER BY timestamp DESC
                    LIMIT ?
                    """,
                    (video_id, limit),
                )
            else:
                cur = self.db.execute(
                    """
                    SELECT * FROM tiktok_comments
                    ORDER BY timestamp DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
            return [dict(r) for r in cur.fetchall()]

    def stats(self) -> Dict[str, Any]:
        with self.lock:
            total_msgs = self.db.execute("SELECT COUNT(*) FROM tiktok_messages").fetchone()[0]
            unseen_chats = self.db.execute("SELECT COUNT(*) FROM tiktok_chats WHERE unread_count > 0").fetchone()[0]
            unreplied = self.db.execute(
                "SELECT COUNT(*) FROM tiktok_chats WHERE unread_count = 0 AND last_message_direction = 'incoming'"
            ).fetchone()[0]
            total_comments = self.db.execute("SELECT COUNT(*) FROM tiktok_comments").fetchone()[0]
            unhandled_comments = self.db.execute("SELECT COUNT(*) FROM tiktok_comments WHERE handled = 0").fetchone()[0]
            return {
                "total_messages": total_msgs,
                "unseen_chats_count": unseen_chats,
                "seen_unreplied_count": unreplied,
                "total_comments": total_comments,
                "unhandled_comments_count": unhandled_comments,
            }

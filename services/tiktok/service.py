"""Application facade for Zaya TikTok integration.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional

from core.event_bus import bus
from core.runtime_paths import mutable_path
from services.tiktok.client import TikTokClient
from services.tiktok.handler import TikTokReplyWorker
from services.tiktok.models import TikTokComment, TikTokConfig, TikTokMessage
from services.tiktok.store import TikTokStore
from services.tiktok.webhook import TikTokWebhookServer

logger = logging.getLogger("zaya.tiktok.service")

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "tiktok.json"


def load_tiktok_config(path: Path = CONFIG_PATH) -> TikTokConfig:
    resolved = mutable_path(path)
    if resolved.is_file():
        try:
            with open(resolved, "r", encoding="utf-8") as f:
                data = json.load(f)
                return TikTokConfig.from_dict(data)
        except Exception as e:
            logger.warning(f"Could not load TikTok config from {resolved}: {e}")
    return TikTokConfig()


def save_tiktok_config(config: TikTokConfig, path: Path = CONFIG_PATH) -> None:
    resolved = mutable_path(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with open(resolved, "w", encoding="utf-8") as f:
        json.dump(config.to_dict(), f, indent=2)


class TikTokService:
    def __init__(
        self,
        config: Optional[TikTokConfig] = None,
        store: Optional[TikTokStore] = None,
        client: Optional[TikTokClient] = None,
    ) -> None:
        self.config = config or load_tiktok_config()
        default_db = Path(__file__).resolve().parents[2] / "memory" / "tiktok.db"
        self.store = store or TikTokStore(mutable_path(default_db))
        self.client = client or TikTokClient(self.config)
        from services.tiktok.chat_simulation import TikTokChatSimulator
        self.simulator = TikTokChatSimulator(self.store, self.client)
        self.worker: Optional[TikTokReplyWorker] = None
        self.server: Optional[TikTokWebhookServer] = None
        self._running = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return

            # Initialize reply worker
            self.worker = TikTokReplyWorker(
                store=self.store,
                client=self.client,
                quiet_seconds=self.config.quiet_seconds,
            )

            # Initialize and start webhook server
            self.server = TikTokWebhookServer(
                config=self.config,
                message_callback=self._on_incoming_message,
                comment_callback=self._on_incoming_comment,
            )
            self.server.start()

            self._running = True
            logger.info("Zaya TikTok Service started successfully.")
            bus.emit("tiktok.service.started", {"port": self.config.webhook_port})

    def close(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False

            if self.server:
                self.server.stop()
                self.server = None

            if self.worker:
                self.worker.close()
                self.worker = None

            logger.info("Zaya TikTok Service stopped.")

    def _on_incoming_message(self, message: TikTokMessage) -> None:
        """Handle incoming DM from webhook."""
        inserted = self.store.save_message(message)
        if inserted:
            logger.info(f"Incoming TikTok DM stored: {message.message_id} from {message.chat_id}")
            bus.emit("tiktok.message.received", message.to_dict())
            if self.config.auto_reply and self.config.auto_reply_dms and self.worker:
                self.worker.enqueue_message(message)

    def _on_incoming_comment(self, comment: TikTokComment) -> None:
        """Handle incoming video comment from webhook."""
        inserted = self.store.save_comment(comment)
        if inserted:
            logger.info(f"Incoming TikTok comment stored: {comment.comment_id} on video {comment.video_id}")
            bus.emit("tiktok.comment.received", comment.to_dict())
            if self.config.auto_reply and self.config.auto_reply_comments and self.worker:
                self.worker.enqueue_comment(comment)

    def send_dm(self, recipient_open_id: str, text: str) -> Dict[str, Any]:
        """Send an outgoing direct message."""
        res = self.client.send_direct_message(recipient_open_id=recipient_open_id, text=text)
        if res.get("success"):
            msg = TikTokMessage(
                message_id=res.get("message_id") or f"out_{int(time.time()*1000)}",
                chat_id=recipient_open_id,
                sender_id="me",
                recipient_id=recipient_open_id,
                text=text,
                timestamp=time.time(),
                direction="outgoing",
                handled=True,
                ai_generated=False,
            )
            self.store.save_message(msg)
        return res

    def reply_comment(self, comment_id: str, video_id: str, text: str) -> Dict[str, Any]:
        """Reply to a video comment."""
        res = self.client.reply_to_comment(comment_id=comment_id, video_id=video_id, text=text)
        if res.get("success"):
            self.store.mark_comment_handled(comment_id=comment_id, reply_id=res.get("reply_id"), ai_reply=text)
        return res

    def list_chats(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.store.list_chats(limit=limit)

    def get_conversation(self, chat_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        return self.store.get_conversation(chat_id, limit=limit)

    def status(self) -> Dict[str, Any]:
        stats = self.store.stats()
        return {
            "service_active": self._running,
            "webhook_port": self.config.webhook_port,
            "webhook_path": self.config.webhook_path,
            "auto_reply": self.config.auto_reply,
            "auto_reply_dms": self.config.auto_reply_dms,
            "auto_reply_comments": self.config.auto_reply_comments,
            "configured": bool(self.config.client_key and self.config.client_secret),
            "has_token": bool(self.config.access_token),
            **stats,
        }


_GLOBAL_SERVICE: Optional[TikTokService] = None
_GLOBAL_LOCK = threading.Lock()


def get_service() -> TikTokService:
    global _GLOBAL_SERVICE
    with _GLOBAL_LOCK:
        if _GLOBAL_SERVICE is None:
            _GLOBAL_SERVICE = TikTokService()
        return _GLOBAL_SERVICE


def reset_service() -> None:
    global _GLOBAL_SERVICE
    with _GLOBAL_LOCK:
        if _GLOBAL_SERVICE is not None:
            _GLOBAL_SERVICE.close()
            _GLOBAL_SERVICE = None

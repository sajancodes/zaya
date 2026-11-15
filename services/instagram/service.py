"""Application facade for Zaya Instagram integration.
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
from services.instagram.client import InstagramClient
from services.instagram.handler import InstagramReplyWorker
from services.instagram.models import InstagramConfig, InstagramMessage
from services.instagram.store import InstagramStore
from services.instagram.webhook import InstagramWebhookServer

logger = logging.getLogger("zaya.instagram.service")

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "instagram.json"


def load_instagram_config(path: Path = CONFIG_PATH) -> InstagramConfig:
    resolved = mutable_path(path)
    if resolved.is_file():
        try:
            with open(resolved, "r", encoding="utf-8") as f:
                data = json.load(f)
                return InstagramConfig.from_dict(data)
        except Exception as e:
            logger.warning(f"Could not load Instagram config from {resolved}: {e}")
    return InstagramConfig()


def save_instagram_config(config: InstagramConfig, path: Path = CONFIG_PATH) -> None:
    resolved = mutable_path(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with open(resolved, "w", encoding="utf-8") as f:
        json.dump(config.to_dict(), f, indent=4)


class InstagramService:
    def __init__(
        self,
        config: Optional[InstagramConfig] = None,
        store: Optional[InstagramStore] = None,
        client: Optional[InstagramClient] = None,
    ) -> None:
        self.config = config or load_instagram_config()
        self.store = store or InstagramStore(mutable_path("memory/instagram.db"))
        self.client = client or InstagramClient(self.config)
        self.worker: Optional[InstagramReplyWorker] = None
        self.webhook: Optional[InstagramWebhookServer] = None
        self.lock = threading.RLock()
        self._started = False

    def start(self) -> None:
        with self.lock:
            if self._started:
                return

            # Start background reply worker
            if not self.worker:
                self.worker = InstagramReplyWorker(
                    store=self.store,
                    client=self.client,
                    quiet_seconds=self.config.quiet_seconds,
                )

            # Start Webhook listener
            if not self.webhook:
                self.webhook = InstagramWebhookServer(
                    config=self.config,
                    message_callback=self.on_incoming_message,
                )
                self.webhook.start()

            self._started = True
            logger.info("InstagramService started successfully.")

    def close(self) -> None:
        with self.lock:
            if not self._started:
                return
            if self.webhook:
                self.webhook.close()
                self.webhook = None
            if self.worker:
                self.worker.close()
                self.worker = None
            self._started = False
            logger.info("InstagramService stopped.")

    def on_incoming_message(self, message: InstagramMessage) -> None:
        """Called by webhook receiver when a new message arrives from Meta."""
        # 1. Deduplicate & persist
        is_new = self.store.save_message(message)
        if not is_new:
            return  # Already seen this message_id

        # 2. Async profile enrichment (if username not yet cached)
        contact = self.store.get_contact(message.sender_id)
        if not contact or not contact.get("username"):
            threading.Thread(
                target=self._enrich_contact,
                args=(message.sender_id,),
                daemon=True,
                name="ZayaInstagramEnrichContact",
            ).start()

        # 3. Publish to system event bus
        bus.publish(
            "instagram.message.received",
            chat_id=message.chat_id,
            sender_id=message.sender_id,
            text=message.text,
            message_id=message.message_id,
        )

        # 4. Enqueue for debounced auto-reply worker if enabled
        if self.config.auto_reply and self.worker:
            self.worker.enqueue(message)

    def _enrich_contact(self, user_id: str) -> None:
        profile = self.client.get_user_profile(user_id)
        if profile and ("username" in profile or "name" in profile):
            self.store.update_contact(
                contact_id=user_id,
                username=profile.get("username", ""),
                name=profile.get("name", ""),
                profile_pic=profile.get("profile_pic", ""),
            )

    def send(self, recipient_id: str, text: str) -> Dict[str, Any]:
        """Send an outgoing DM manually as Sajan / Zaya."""
        res = self.client.send_message(recipient_id, text)
        if res.get("success"):
            import uuid
            msg = InstagramMessage(
                message_id=res.get("message_id") or f"out_{uuid.uuid4().hex[:12]}",
                chat_id=recipient_id,
                sender_id="me",
                recipient_id=recipient_id,
                text=text,
                timestamp=time.time(),
                direction="outgoing",
                ai_generated=False,
                handled=True,
            )
            self.store.save_message(msg)
            bus.publish("instagram.message.sent", chat_id=recipient_id, text=text)
        return res

    def status(self) -> Dict[str, Any]:
        webhook_running = bool(self.webhook and self.webhook.is_running)
        has_token = bool(self.config.page_access_token)

        token_info = {}
        if has_token:
            token_info = self.client.verify_account()

        chats = self.store.list_chats(limit=100)
        total_unread = sum(c.get("unread_count", 0) for c in chats)

        return {
            "service_active": self._started,
            "webhook_listening": webhook_running,
            "webhook_port": self.config.webhook_port,
            "webhook_path": self.config.webhook_path,
            "auto_reply_enabled": self.config.auto_reply,
            "has_page_token": has_token,
            "token_verification": token_info,
            "total_chats": len(chats),
            "total_unread_messages": total_unread,
        }

    def list_chats(self, limit: int = 20) -> List[Dict[str, Any]]:
        return self.store.list_chats(limit=limit)

    def get_conversation(self, chat_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        return self.store.get_conversation(chat_id, limit=limit)

    def set_mode(self, chat_id: str, mode: str) -> None:
        self.store.set_chat_mode(chat_id, mode)


_SERVICE: Optional[InstagramService] = None
_SERVICE_LOCK = threading.Lock()


def get_service() -> InstagramService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = InstagramService()
        return _SERVICE

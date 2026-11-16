"""Application facade for Zaya Instagram integration.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import shutil
import subprocess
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
        default_db = Path(__file__).resolve().parents[2] / "memory" / "instagram.db"
        self.store = store or InstagramStore(mutable_path(default_db))
        self.client = client or InstagramClient(self.config)
        from services.instagram.chat_simulation import InstagramChatSimulator
        self.simulator = InstagramChatSimulator(self.store, self.client)
        self.worker: Optional[InstagramReplyWorker] = None
        self.webhook: Optional[InstagramWebhookServer] = None
        self.lock = threading.RLock()
        self._started = False
        self._stop_event = threading.Event()
        self._poller_thread: Optional[threading.Thread] = None
        self._supervisor_thread: Optional[threading.Thread] = None
        self._tunnel_proc: Optional[subprocess.Popen] = None
        self._poller_last_seen: Dict[str, str] = {}

    def start(self) -> None:
        with self.lock:
            if self._started:
                return

            self._stop_event.clear()

            # Ensure ngrok tunnel is up if auto_tunnel is enabled
            if self.config.auto_tunnel:
                self._ensure_tunnel()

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

            # Start Polling Monitor thread
            self._poller_thread = threading.Thread(
                target=self._poll_loop,
                daemon=True,
                name="ZayaInstagramPoller",
            )
            self._poller_thread.start()

            # Start Supervisor thread for self-healing and auto-restarting components
            self._supervisor_thread = threading.Thread(
                target=self._supervise,
                daemon=True,
                name="ZayaInstagramSupervisor",
            )
            self._supervisor_thread.start()

            self._started = True
            logger.info("InstagramService started successfully (Dual Engine: Webhook + Poller with Self-Healing Supervisor).")

    def _ensure_tunnel(self) -> None:
        """Start or verify permanent ngrok tunnel process."""
        if not self.config.ngrok_domain or not shutil.which("ngrok"):
            return

        if self._tunnel_proc and self._tunnel_proc.poll() is None:
            return  # Tunnel process already active

        # Check if an ngrok process is already active and serving our domain
        try:
            import json
            import urllib.request
            req = urllib.request.Request("http://127.0.0.1:4040/api/tunnels", headers={"User-Agent": "Zaya"})
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                data = json.loads(resp.read().decode())
                for t in data.get("tunnels", []):
                    if self.config.ngrok_domain in t.get("public_url", ""):
                        return
        except Exception:
            pass

        cmd = [
            "ngrok",
            "http",
            f"--domain={self.config.ngrok_domain}",
            str(self.config.webhook_port),
        ]
        try:
            self._tunnel_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info(f"Auto-started ngrok tunnel for {self.config.ngrok_domain} on port {self.config.webhook_port}")
        except Exception as e:
            logger.warning(f"Could not auto-start ngrok tunnel: {e}")

    def _supervise(self) -> None:
        """Periodic self-healing check every 10 seconds."""
        while not self._stop_event.wait(10.0):
            try:
                if self.config.auto_tunnel:
                    self._ensure_tunnel()
                if self._poller_thread and not self._poller_thread.is_alive():
                    logger.warning("Instagram poller thread died; restarting...")
                    self._poller_thread = threading.Thread(
                        target=self._poll_loop,
                        daemon=True,
                        name="ZayaInstagramPoller",
                    )
                    self._poller_thread.start()
            except Exception as e:
                logger.debug(f"Supervisor error: {e}")

    def close(self) -> None:
        with self.lock:
            if not self._started:
                return
            self._stop_event.set()
            if self.webhook:
                self.webhook.close()
                self.webhook = None
            if self.worker:
                self.worker.close()
                self.worker = None
            if self._poller_thread:
                self._poller_thread.join(timeout=2.0)
                self._poller_thread = None
            if self._supervisor_thread:
                self._supervisor_thread.join(timeout=2.0)
                self._supervisor_thread = None
            if self._tunnel_proc:
                try:
                    self._tunnel_proc.terminate()
                    self._tunnel_proc.wait(timeout=2.0)
                except Exception:
                    pass
                self._tunnel_proc = None
            self._started = False
            logger.info("InstagramService stopped.")

    def _poll_loop(self) -> None:
        """Poll Instagram conversations every few seconds as a fallback to catch messages dropped by Meta in Dev mode."""
        while not self._stop_event.wait(self.config.poll_interval):
            try:
                self._poll_inbox()
            except Exception as e:
                logger.debug(f"Polling error: {e}")

    def _poll_inbox(self) -> None:
        threads = self.client.fetch_latest_conversations(limit=5)
        for thread in threads:
            thread_id = thread.get("id")
            updated_time = thread.get("updated_time")
            if not thread_id:
                continue

            if self._poller_last_seen.get(thread_id) == updated_time:
                continue

            # Fetch the latest message from this updated thread
            latest = self.client.fetch_thread_latest_message(thread_id)
            self._poller_last_seen[thread_id] = updated_time

            if not latest:
                continue

            sender = latest.get("from", {})
            sender_id = str(sender.get("id") or "")
            my_ig_id = self.config.instagram_account_id.strip()

            # Only handle incoming messages from contacts (not our own messages)
            if sender_id and sender_id != my_ig_id:
                mid = str(latest.get("id") or "")
                text = str(latest.get("message") or "").strip()
                if not mid or not text:
                    continue

                if self.store.is_duplicate(mid):
                    continue

                msg = InstagramMessage(
                    message_id=mid,
                    chat_id=sender_id,
                    sender_id=sender_id,
                    recipient_id=my_ig_id,
                    text=text,
                    timestamp=time.time(),
                    direction="incoming",
                    handled=False,
                    ai_generated=False,
                )
                logger.info(f"Poller detected new Instagram message from {sender.get('username') or sender_id}: {text}")
                self.on_incoming_message(msg)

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
        target_id = self.store.resolve_contact(recipient_id) or recipient_id
        res = self.client.send_message(target_id, text)
        if res.get("success"):
            import uuid
            msg = InstagramMessage(
                message_id=res.get("message_id") or f"out_{uuid.uuid4().hex[:12]}",
                chat_id=target_id,
                sender_id="me",
                recipient_id=target_id,
                text=text,
                timestamp=time.time(),
                direction="outgoing",
                ai_generated=False,
                handled=True,
            )
            self.store.save_message(msg)
            bus.publish("instagram.message.sent", chat_id=target_id, text=text)
        return res

    def status(self) -> Dict[str, Any]:
        webhook_running = bool(self.webhook and self.webhook.is_running)
        has_token = bool(self.config.page_access_token)

        token_info = {}
        if has_token:
            token_info = self.client.verify_account()

        unseen_chats = self.store.get_unseen_chats(limit=100)
        unreplied_chats = self.store.get_seen_unreplied_chats(limit=100)
        total_unseen_msgs = sum(c.get("unread_count", 0) for c in unseen_chats)
        all_chats = self.store.list_chats(limit=100)

        return {
            "service_active": self._started,
            "webhook_listening": webhook_running,
            "webhook_port": self.config.webhook_port,
            "webhook_path": self.config.webhook_path,
            "auto_reply_enabled": self.config.auto_reply,
            "has_page_token": has_token,
            "token_verification": token_info,
            "total_chats": len(all_chats),
            "unseen_chats_count": len(unseen_chats),
            "total_unread_messages": total_unseen_msgs,
            "seen_unreplied_count": len(unreplied_chats),
            "unseen_chats": unseen_chats,
            "seen_unreplied_chats": unreplied_chats,
        }

    def list_chats(self, limit: int = 20) -> List[Dict[str, Any]]:
        return self.store.list_chats(limit=limit)

    def get_conversation(self, chat_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        target_id = self.store.resolve_contact(chat_id) or chat_id
        return self.store.get_conversation(target_id, limit=limit)

    def set_mode(self, chat_id: str, mode: str) -> None:
        resolved = self.store.resolve_contact(chat_id)
        self.store.set_chat_mode(resolved or chat_id, mode)

    def simulate(self, identifier: str, limit: int = 50, mark_as_seen: bool = False) -> Dict[str, Any]:
        """Simulate a full visual Instagram chat screen with emotional intelligence and seen state."""
        return self.simulator.simulate(identifier, limit=limit, mark_as_seen=mark_as_seen)

    def simulate_all(self, limit_per_chat: int = 30) -> Dict[str, Any]:
        """Simulate all active Instagram chats with executive inbox digest."""
        return self.simulator.simulate_all(limit_per_chat=limit_per_chat)

    def get_contact_profile(self, identifier: str) -> Dict[str, Any]:
        """Get contact relationship, emotional tone, and notes."""
        return self.simulator.get_contact_profile(identifier)

    def update_contact_profile(self, identifier: str, **kwargs) -> Dict[str, Any]:
        """Update contact relationship, emotional tone, and notes."""
        return self.simulator.update_contact_profile(identifier, **kwargs)


_SERVICE: Optional[InstagramService] = None
_SERVICE_LOCK = threading.Lock()


def get_service() -> InstagramService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = InstagramService()
        return _SERVICE


def close_if_started() -> None:
    """Release Instagram service resources on desktop exit without instantiating if never started."""
    global _SERVICE
    with _SERVICE_LOCK:
        service = _SERVICE
    if service is not None:
        service.close()

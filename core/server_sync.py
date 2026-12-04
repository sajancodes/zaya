"""Desktop synchronization client with Zaya's 24/7 remote Node.js backend.
Created and developed by Sajan Rai for Zaya.

Responsibilities:
1. Periodically sends presence heartbeats (owner online + activity summary) to the remote server.
2. Stores remote messages in their corresponding local inboxes.
3. Queues offline WhatsApp alerts in the same durable inbox used by the live bridge.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional
import urllib.request
import urllib.error

from core.event_bus import bus
from core.runtime_paths import get_user_data_dir
from core.session_activity import activity
from services.whatsapp.models import Message

logger = logging.getLogger("zaya.server_sync")

CONFIG_FILE = get_user_data_dir() / "config" / "server_sync.json"


def load_sync_config() -> Dict[str, Any]:
    """Load server sync config from environment or user data config."""
    cfg = {
        "enabled": os.environ.get("ZAYA_SERVER_SYNC_ENABLED", "0") == "1",
        "url": os.environ.get("ZAYA_SERVER_SYNC_URL", "").rstrip("/"),
        "token": os.environ.get("ZAYA_SERVER_SYNC_TOKEN", ""),
        "heartbeat_interval": os.environ.get("ZAYA_SERVER_HEARTBEAT_INTERVAL", "45"),
    }
    if CONFIG_FILE.is_file():
        try:
            stored = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                cfg.update({k: v for k, v in stored.items() if v is not None})
        except Exception as e:
            logger.warning("Failed to load server_sync.json: %s", e)
    return cfg


def save_sync_config(cfg: Dict[str, Any]) -> None:
    """Save sync config to user data directory."""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


class ServerSyncClient:
    def __init__(self, url: str, token: str, timeout: float = 6.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, endpoint: str, data: Optional[Dict[str, Any]] = None, method: str = "GET") -> Dict[str, Any]:
        target = f"{self.url}{endpoint}"
        body = json.dumps(data).encode("utf-8") if data is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "User-Agent": "ZayaDesktop/1.0",
        }
        req = urllib.request.Request(target, data=body, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            content = resp.read().decode("utf-8")
            return json.loads(content)

    def send_heartbeat(self, status: str = "online", current_activity: Optional[List[Dict[str, Any]]] = None) -> bool:
        if not self.url or not self.token:
            return False
        payload = {
            "deviceId": "desktop_main",
            "status": status,
            "activity": current_activity if current_activity is not None else activity.snapshot(),
        }
        try:
            res = self._request("/api/presence/heartbeat", data=payload, method="POST")
            return bool(res.get("success"))
        except Exception as e:
            logger.debug("Server heartbeat failed: %s", e)
            return False

    def fetch_offline_messages(self, limit: int = 100) -> Dict[str, Any]:
        if not self.url or not self.token:
            return {"success": False, "messages": [], "alerts": []}
        try:
            return self._request(f"/api/sync/offline-messages?limit={limit}", method="GET")
        except Exception as e:
            logger.warning("Failed to fetch offline messages from server: %s", e)
            return {"success": False, "messages": [], "alerts": []}

    def acknowledge_sync(self, message_ids: List[str], alert_ids: List[str]) -> bool:
        if not self.url or not self.token or (not message_ids and not alert_ids):
            return True
        try:
            res = self._request("/api/sync/ack", data={"messageIds": message_ids, "alertIds": alert_ids}, method="POST")
            return bool(res.get("success"))
        except Exception as e:
            logger.warning("Failed to acknowledge sync: %s", e)
            return False


class ServerSyncWorker:
    def __init__(self, store: Any = None, config: Optional[Dict[str, Any]] = None, *, instagram_store=None) -> None:
        self.store = store
        self.instagram_store = instagram_store
        self.config = config or load_sync_config()
        self.client = ServerSyncClient(self.config.get("url", ""), self.config.get("token", ""))
        try:
            self.interval = max(5, int(self.config.get("heartbeat_interval", 45)))
        except (TypeError, ValueError):
            self.interval = 45
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not (self.config.get("enabled") and self.client.url and self.client.token):
            return
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run_loop, daemon=True, name="ZayaServerSyncWorker")
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        try:
            while not self.stop_event.is_set():
                self.client.send_heartbeat(status="online")
                if not self.stop_event.is_set():
                    try:
                        self.sync_offline_messages()
                    except Exception:
                        logger.exception("Offline inbox sync failed")
                self.stop_event.wait(self.interval)
        finally:
            self.client.send_heartbeat(status="offline", current_activity=[])

    def _instagram_inbox(self):
        if self.instagram_store is None:
            from services.instagram.service import get_service
            self.instagram_store = get_service().store
        return self.instagram_store

    def sync_offline_messages(self) -> int:
        if not self.client.url or not self.client.token:
            return 0
        data = self.client.fetch_offline_messages(limit=200)
        message_ids = []
        alert_ids = []

        for item in data.get("messages", []):
            try:
                chat_id = item["chat_id"]
                message_id = item["message_id"]
                direction = item.get("direction", "incoming")
                fields = dict(
                    message_id=message_id, sender_id=item.get("sender_id", chat_id),
                    text=item.get("text", ""), timestamp=float(item.get("timestamp", time.time())),
                    direction=direction, ai_generated=bool(item.get("ai_generated", 0)),
                    reply_to_id=item.get("reply_to_id"),
                )
                if chat_id.startswith("ig_"):
                    from services.instagram.models import InstagramMessage
                    contact_id = chat_id.removeprefix("ig_")
                    recipient_id = contact_id if direction == "outgoing" else "me"
                    self._instagram_inbox().save_message(
                        InstagramMessage(chat_id=contact_id, recipient_id=recipient_id, handled=True, **fields)
                    )
                elif self.store is not None:
                    self.store.ingest(Message(chat_id=chat_id, source="server_sync", **fields))
                else:
                    continue
                message_ids.append(message_id)
            except Exception:
                logger.exception("Could not store a synchronized message")

        for alert in data.get("alerts", []):
            try:
                if self._store_alert(alert):
                    alert_ids.append(alert["alert_id"])
            except Exception:
                logger.exception("Could not store a synchronized alert")

        if (message_ids or alert_ids) and self.client.acknowledge_sync(message_ids, alert_ids):
            logger.info("Synced %d messages and %d alerts from remote server.", len(message_ids), len(alert_ids))
        return len(message_ids)

    def _store_alert(self, alert: dict) -> bool:
        chat_id = alert["chat_id"]
        message_id = alert["message_id"]
        reason = str(alert.get("reason") or "Message received while offline")[:160]
        if chat_id.startswith("ig_"):
            ig_chat_id = chat_id.removeprefix("ig_")
            if self._instagram_inbox().record_alert(alert["alert_id"], ig_chat_id, message_id, reason):
                bus.publish(
                    "instagram.alert",
                    alert_id=alert["alert_id"],
                    chat_id=ig_chat_id,
                    message_id=message_id,
                    reason=reason,
                    summary=f"Instagram alert from {ig_chat_id}: {reason}",
                )
            return True
        if self.store is None:
            return False
        rows = self.store.rows(
            "SELECT chat_id,sender_id,text,timestamp FROM wa_messages WHERE message_id=? AND direction='incoming'",
            (message_id,),
        )
        if not rows or rows[0]["chat_id"] != self.store.canonical_chat(chat_id):
            return False
        row = rows[0]
        try:
            score = max(0, min(100, int(alert.get("score", alert.get("importance_score", 0)))))
        except (TypeError, ValueError):
            score = 0
        notify = score >= 85 or alert.get("notify_owner") is True or alert.get("pass_along") is True
        message = Message(message_id=message_id, source="server_sync", direction="incoming", **row)
        if self.store.alert(message, score, "urgent" if notify else "normal", reason, notify_owner=notify):
            bus.publish("whatsapp.alert.created", chat_id=chat_id, message_id=message_id, score=score, notify_owner=notify)
        return True

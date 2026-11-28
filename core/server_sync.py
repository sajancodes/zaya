"""Desktop synchronization client with Zaya's 24/7 remote Node.js backend.
Created and developed by Sajan Rai for Zaya.

Responsibilities:
1. Periodically sends presence heartbeats (owner online + activity summary) to the remote server.
2. Synchronizes offline messages and queued alerts from the remote server into local WhatsAppStore.
3. Notifies owner via voice/desktop banner if urgent messages were queued while offline.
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
        "heartbeat_interval": int(os.environ.get("ZAYA_SERVER_HEARTBEAT_INTERVAL", "45")),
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
    def __init__(self, store: Any = None, config: Optional[Dict[str, Any]] = None) -> None:
        self.store = store
        self.config = config or load_sync_config()
        self.client = ServerSyncClient(self.config.get("url", ""), self.config.get("token", ""))
        self.interval = self.config.get("heartbeat_interval", 45)
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not self.config.get("enabled") or not self.config.get("url"):
            logger.info("Server sync is disabled or unconfigured.")
            return

        self.stop_event.clear()
        # Perform initial sync
        self.sync_offline_messages()

        self.thread = threading.Thread(target=self._run_loop, daemon=True, name="ZayaServerSyncWorker")
        self.thread.start()
        logger.info("ServerSyncWorker started (heartbeat every %ds).", self.interval)

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            # Send explicit offline ping
            try:
                self.client.send_heartbeat(status="offline")
            except Exception:
                pass
            self.thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        while not self.stop_event.wait(self.interval):
            self.client.send_heartbeat(status="online")

    def sync_offline_messages(self) -> int:
        """Download and ingest messages handled by the remote server while desktop was offline."""
        if not self.client.url or not self.client.token:
            return 0

        data = self.client.fetch_offline_messages(limit=200)
        messages = data.get("messages", [])
        alerts = data.get("alerts", [])

        synced_msg_ids = []
        synced_alert_ids = []

        if self.store and messages:
            for item in messages:
                try:
                    msg = Message(
                        message_id=item["message_id"],
                        chat_id=item["chat_id"],
                        sender_id=item.get("sender_id", item["chat_id"]),
                        text=item.get("text", ""),
                        timestamp=float(item.get("timestamp", time.time())),
                        direction=item.get("direction", "incoming"),
                        source="server_sync",
                        display_name="",
                        ai_generated=bool(item.get("ai_generated", 0)),
                        reply_to_id=item.get("reply_to_id"),
                        complete=True,
                    )
                    self.store.ingest(msg)
                    synced_msg_ids.append(msg.message_id)
                except Exception as e:
                    logger.warning("Error ingesting synced message %s: %s", item.get("message_id"), e)

        if alerts:
            urgent = []
            for alert in alerts:
                synced_alert_ids.append(alert["alert_id"])
                reason = str(alert.get("reason", "Urgent message received while offline"))[:160]
                raw_score = alert.get("score", alert.get("importance_score"))
                try:
                    score = int(raw_score)
                except (TypeError, ValueError):
                    score = 0
                bus.publish("system.warning", summary=f"Zaya Offline Alert: {reason}")
                if score >= 70 or alert.get("notify_owner") or alert.get("pass_along"):
                    urgent.append((score, reason))
            urgent.sort(key=lambda entry: entry[0], reverse=True)

            # Voice the actual urgent / pass-along alerts (with their scores),
            # not just a count that hides what needed attention.
            if urgent:
                details = [
                    f"{reason}" + (f", priority {score}" if score else "")
                    for score, reason in urgent[:3]
                ]
                voice = "Welcome back Sajan! While you were away: " + "; ".join(details) + "."
            else:
                voice = (
                    f"Welcome back Sajan! While you were away, Zaya noted "
                    f"{len(messages)} messages and queued {len(alerts)} alerts."
                )
            bus.publish("voice.speak", text=voice)

        if synced_msg_ids or synced_alert_ids:
            self.client.acknowledge_sync(synced_msg_ids, synced_alert_ids)
            logger.info("Synced %d messages and %d alerts from remote server.", len(synced_msg_ids), len(synced_alert_ids))

        return len(synced_msg_ids)

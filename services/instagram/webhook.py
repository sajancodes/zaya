"""Meta Instagram Webhook Receiver for verification and event ingestion.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import threading
import time
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from services.instagram.models import InstagramConfig, InstagramMessage

logger = logging.getLogger("zaya.instagram.webhook")


class InstagramWebhookHandler(BaseHTTPRequestHandler):
    """HTTP Request handler for Meta Webhook challenges and payload deliveries."""

    def log_message(self, format, *args):
        # Do not log private message bodies or query params to console
        return

    @property
    def server_config(self) -> InstagramConfig:
        return self.server.config  # type: ignore

    @property
    def message_callback(self) -> Callable[[InstagramMessage], None]:
        return self.server.message_callback  # type: ignore

    def do_GET(self) -> None:
        """Handle Meta Webhook verification handshake."""
        parsed = urlparse(self.path)
        expected_path = self.server_config.webhook_path.rstrip("/")
        if parsed.path.rstrip("/") != expected_path:
            self.send_response(404)
            self.end_headers()
            return

        params = parse_qs(parsed.query)
        hub_mode = params.get("hub.mode", [""])[0]
        verify_token = params.get("hub.verify_token", [""])[0]
        challenge = params.get("hub.challenge", [""])[0]

        expected_token = self.server_config.verify_token
        if (hub_mode == "subscribe" and challenge
                and expected_token not in {"", "zaya_ig_webhook_verify_token"}
                and hmac.compare_digest(verify_token.encode(), expected_token.encode())):
            logger.info("Instagram Webhook verified successfully by Meta challenge handshake.")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(challenge.encode("utf-8"))
        else:
            logger.warning("Instagram Webhook verification failed (token mismatch or invalid mode).")
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"Forbidden")

    def do_POST(self) -> None:
        """Handle incoming Instagram event notifications."""
        parsed = urlparse(self.path)
        expected_path = self.server_config.webhook_path.rstrip("/")
        if parsed.path.rstrip("/") != expected_path:
            self.send_response(404)
            self.end_headers()
            return

        # Read body
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 1_000_000:
                self.send_response(413)
                self.end_headers()
                return
            body = self.rfile.read(length)
        except Exception as e:
            logger.error(f"Failed to read webhook payload: {e}")
            self.send_response(400)
            self.end_headers()
            return

        # Cryptographic signature validation with Meta App Secret
        app_secret = self.server_config.app_secret.strip()
        if not (app_secret or "").strip():
            self.send_error(403)
            return
        if app_secret:
            sig_header = self.headers.get("X-Hub-Signature-256", "")
            if not sig_header.startswith("sha256="):
                logger.warning("Missing or malformed X-Hub-Signature-256 header.")
                self.send_response(403)
                self.end_headers()
                return

            expected_sig = hmac.new(
                app_secret.encode("utf-8"), body, hashlib.sha256
            ).hexdigest()
            provided_sig = sig_header[7:]

            if not hmac.compare_digest(expected_sig, provided_sig):
                logger.warning("HMAC signature verification failed for incoming Meta webhook.")
                self.send_response(403)
                self.end_headers()
                return

        # Parse JSON
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            self.send_response(400)
            self.end_headers()
            return

        # Meta requires an immediate 200 OK
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

        # Process events asynchronously/dispatch to callback
        self._dispatch_events(payload)

    def _dispatch_events(self, payload: dict) -> None:
        obj = payload.get("object")
        if obj not in {"instagram", "page"}:
            return

        for entry in payload.get("entry", []):
            # Normal messaging event
            for messaging_event in entry.get("messaging", []):
                self._handle_messaging_event(messaging_event)

    def _handle_messaging_event(self, event: dict) -> None:
        sender_id = str(event.get("sender", {}).get("id") or "")
        recipient_id = str(event.get("recipient", {}).get("id") or "")
        msg = event.get("message")

        # Skip if not a regular message, or if it is an echo message
        if not msg or msg.get("is_echo"):
            return

        mid = str(msg.get("mid") or "")
        text = str(msg.get("text") or "")
        attachments = msg.get("attachments", [])
        raw_ts = event.get("timestamp")
        timestamp = (float(raw_ts) / 1000.0) if raw_ts else time.time()

        message = InstagramMessage(
            message_id=mid,
            chat_id=sender_id,  # For incoming DM, chat_id is sender's IGSID
            sender_id=sender_id,
            recipient_id=recipient_id,
            text=text,
            timestamp=timestamp,
            direction="incoming",
            attachments=attachments,
            handled=False,
            ai_generated=False,
            raw_payload=event,
        )

        try:
            self.message_callback(message)
        except Exception as e:
            logger.error(f"Error in Instagram message callback: {e}")


class InstagramWebhookServer:
    """Manages the background HTTP server for receiving Meta webhooks."""

    def __init__(
        self,
        config: InstagramConfig,
        message_callback: Callable[[InstagramMessage], None],
        host: str = "127.0.0.1",
    ) -> None:
        self.config = config
        self.message_callback = message_callback
        self.host = host
        self.port = config.webhook_port
        self.server: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self._running = threading.Event()

    def start(self) -> None:
        if self._running.is_set():
            return

        try:
            self.server = ThreadingHTTPServer((self.host, self.port), InstagramWebhookHandler)
            self.server.config = self.config  # type: ignore
            self.server.message_callback = self.message_callback  # type: ignore
            self.server.daemon_threads = True

            self._running.set()
            self.thread = threading.Thread(
                target=self._serve,
                daemon=True,
                name="ZayaInstagramWebhookServer",
            )
            self.thread.start()
            logger.info(f"Instagram Webhook listening on {self.host}:{self.port}{self.config.webhook_path}")
        except Exception as e:
            self._running.clear()
            logger.error(f"Failed to start Instagram Webhook server: {e}")
            raise

    def _serve(self) -> None:
        while self._running.is_set() and self.server:
            try:
                self.server.handle_request()
            except Exception:
                if not self._running.is_set():
                    break

    def close(self) -> None:
        self._running.clear()
        if self.server:
            try:
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        if self.thread:
            self.thread.join(timeout=2.0)
            self.thread = None

    @property
    def is_running(self) -> bool:
        return self._running.is_set() and self.server is not None

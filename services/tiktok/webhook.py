"""TikTok Webhook Receiver for verification and event ingestion.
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
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlparse

from services.tiktok.models import TikTokComment, TikTokConfig, TikTokMessage

logger = logging.getLogger("zaya.tiktok.webhook")


class TikTokWebhookHandler(BaseHTTPRequestHandler):
    """HTTP Request handler for TikTok Webhook challenges and event deliveries."""

    def log_message(self, format, *args):
        # Do not leak private message bodies or query params to console
        return

    @property
    def server_config(self) -> TikTokConfig:
        return self.server.config  # type: ignore

    @property
    def message_callback(self) -> Optional[Callable[[TikTokMessage], None]]:
        return getattr(self.server, "message_callback", None)

    @property
    def comment_callback(self) -> Optional[Callable[[TikTokComment], None]]:
        return getattr(self.server, "comment_callback", None)

    def do_GET(self) -> None:
        """Handle TikTok GET webhook verification challenge handshake."""
        parsed = urlparse(self.path)
        expected_path = self.server_config.webhook_path.rstrip("/")
        if parsed.path.rstrip("/") != expected_path:
            self.send_response(404)
            self.end_headers()
            return

        params = parse_qs(parsed.query)
        challenge = params.get("challenge", [""])[0] or params.get("hub.challenge", [""])[0]
        token = params.get("verify_token", [""])[0] or params.get("hub.verify_token", [""])[0]

        expected_token = self.server_config.verify_token.strip()
        if challenge and (expected_token in {"", "zaya_tiktok_webhook_verify_token"}
                          or not hmac.compare_digest(token.encode(), expected_token.encode())):
            logger.warning("TikTok Webhook verification failed: verify_token missing or mismatched.")
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"Forbidden")
            return

        if challenge:
            logger.info("TikTok Webhook verified successfully by GET challenge.")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(challenge.encode("utf-8"))
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def do_POST(self) -> None:
        """Handle incoming TikTok event notifications and POST verification."""
        parsed = urlparse(self.path)
        expected_path = self.server_config.webhook_path.rstrip("/")
        if parsed.path.rstrip("/") != expected_path:
            self.send_response(404)
            self.end_headers()
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 1_000_000:
                self.send_response(413)
                self.end_headers()
                return
            body = self.rfile.read(length)
        except Exception as e:
            logger.error(f"Failed to read TikTok webhook payload: {e}")
            self.send_response(400)
            self.end_headers()
            return

        # Cryptographic signature validation with TikTok Client Secret
        client_secret = self.server_config.client_secret.strip()
        sig_header = (
            self.headers.get("TikTok-Signature", "")
            or self.headers.get("X-TikTok-Signature", "")
            or self.headers.get("X-Hub-Signature-256", "")
        )
        # A configured client secret makes the signature mandatory: an absent
        # header must be rejected just like a bad HMAC.
        if not (client_secret or "").strip():
            self.send_error(403)
            return
        if client_secret:
            if not sig_header:
                logger.warning("Missing TikTok signature header; incoming webhook rejected.")
                self.send_response(403)
                self.end_headers()
                return
            if sig_header.startswith("sha256="):
                provided_sig = sig_header[7:]
            else:
                provided_sig = sig_header

            expected_sig = hmac.new(
                client_secret.encode("utf-8"), body, hashlib.sha256
            ).hexdigest()

            if not hmac.compare_digest(expected_sig, provided_sig):
                logger.warning("HMAC signature verification failed for incoming TikTok webhook.")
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

        # Handle POST verify_webhook challenge from TikTok
        event = str(payload.get("event") or "").strip()
        challenge = payload.get("challenge") or (payload.get("content", {}) if isinstance(payload.get("content"), str) else "")
        if event == "verify_webhook" or challenge:
            logger.info("TikTok Webhook verified successfully by POST challenge.")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            resp_body = json.dumps({"challenge": challenge, "status": "ok"}).encode("utf-8")
            self.wfile.write(resp_body)
            return

        # Dispatch events before returning 200 OK so callers/tests observe durable ingestion
        self._dispatch_event(payload)

        # Return 200 OK for event delivery
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def _dispatch_event(self, payload: Dict[str, Any]) -> None:
        """Parse incoming TikTok webhook events and invoke callbacks."""
        try:
            event = str(payload.get("event") or "").strip()
            content = payload.get("content") or payload.get("data") or {}

            # Direct Message Event
            if "direct_message" in event or "im.message" in event or event == "im.direct_message":
                msg_id = str(content.get("message_id") or content.get("mid") or f"tt_msg_{time.time()}")
                chat_id = str(content.get("conversation_id") or content.get("sender_open_id") or content.get("from_user_id") or "")
                sender_id = str(content.get("sender_open_id") or content.get("from_user_id") or chat_id)
                recipient_id = str(content.get("recipient_open_id") or self.server_config.open_id or "me")
                # Extract text safely without ternary precedence issues
                raw_text = content.get("text")
                if not raw_text and isinstance(content.get("content"), dict):
                    raw_text = content.get("content", {}).get("text")
                elif not raw_text and isinstance(content.get("content"), str):
                    raw_text = content.get("content")
                text = str(raw_text or "").strip()

                if chat_id and text and self.message_callback:
                    msg = TikTokMessage(
                        message_id=msg_id,
                        chat_id=chat_id,
                        sender_id=sender_id,
                        recipient_id=recipient_id,
                        text=text,
                        timestamp=float(payload.get("create_time") or time.time()),
                        direction="incoming",
                        raw_payload=payload,
                    )
                    self.message_callback(msg)

            # Video Comment Event
            elif "comment" in event:
                comment_id = str(content.get("comment_id") or f"tt_cmt_{time.time()}")
                video_id = str(content.get("video_id") or "")
                user_id = str(content.get("user_id") or content.get("user_open_id") or "")
                username = str(content.get("username") or content.get("user_name") or "")
                text = str(content.get("text") or content.get("comment_text") or "")

                if comment_id and text and self.comment_callback:
                    cmt = TikTokComment(
                        comment_id=comment_id,
                        video_id=video_id,
                        user_id=user_id,
                        username=username,
                        text=text,
                        timestamp=float(payload.get("create_time") or time.time()),
                        parent_comment_id=content.get("parent_comment_id"),
                        raw_payload=payload,
                    )
                    self.comment_callback(cmt)

        except Exception as e:
            logger.error(f"Error dispatching TikTok webhook event: {e}", exc_info=True)


class TikTokWebhookServer:
    """Embedded HTTP server for receiving TikTok webhook notifications."""

    def __init__(
        self,
        config: TikTokConfig,
        message_callback: Optional[Callable[[TikTokMessage], None]] = None,
        comment_callback: Optional[Callable[[TikTokComment], None]] = None,
    ) -> None:
        self.config = config
        self.message_callback = message_callback
        self.comment_callback = comment_callback
        self.server: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self._running = False

    def start(self) -> None:
        if self._running:
            return
        addr = ("127.0.0.1", self.config.webhook_port)
        self.server = ThreadingHTTPServer(addr, TikTokWebhookHandler)
        self.server.config = self.config  # type: ignore
        self.server.message_callback = self.message_callback  # type: ignore
        self.server.comment_callback = self.comment_callback  # type: ignore

        self._running = True
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name="ZayaTikTokWebhook",
            daemon=True,
        )
        self.thread.start()
        logger.info(f"TikTok webhook server listening on port {self.config.webhook_port} at {self.config.webhook_path}")

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        logger.info("TikTok webhook server stopped.")

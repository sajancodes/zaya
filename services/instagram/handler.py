"""Bounded isolated Instagram reply worker with debouncing and safe policy dispatch.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional
import uuid

from core.event_bus import bus
from services.instagram.client import InstagramClient
from services.instagram.models import InstagramMessage
from services.instagram.policy import generate_reply
from services.instagram.store import InstagramStore

logger = logging.getLogger("zaya.instagram.handler")


class InstagramReplyWorker:
    def __init__(
        self,
        store: InstagramStore,
        client: InstagramClient,
        reply_generator: Callable = generate_reply,
        quiet_seconds: float = 2.0,
    ) -> None:
        self.store = store
        self.client = client
        self.reply_generator = reply_generator
        self.quiet_seconds = quiet_seconds
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ZayaInstagram")
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._pending: Dict[str, Dict[str, Any]] = {}
        self.closed = False

    def enqueue(self, message: InstagramMessage) -> None:
        """Enqueue an incoming message for debounced processing."""
        chat_id = str(message.chat_id)

        with self._condition:
            if self.closed:
                return

            # Check if chat is in auto mode
            chat = self.store.get_chat(chat_id)
            mode = (chat.get("mode") if chat else "auto") or "auto"
            if mode != "auto":
                logger.info(f"Instagram chat {chat_id} is in mode '{mode}'; skipping auto-reply.")
                self.store.mark_handled(message.message_id)
                return

            pending = self._pending.get(chat_id)
            if pending is None:
                pending = self._pending[chat_id] = {
                    "messages": {},
                    "updated": time.monotonic(),
                    "in_flight": False,
                }
                self.pool.submit(self._drain_chat, chat_id)

            pending["messages"][message.message_id] = message
            pending["updated"] = time.monotonic()
            self._condition.notify_all()

    def _drain_chat(self, chat_id: str) -> None:
        """Wait for quiet interval, then process aggregated messages for the chat."""
        while True:
            with self._condition:
                if self.closed:
                    return
                pending = self._pending.get(chat_id)
                if not pending or not pending["messages"]:
                    self._pending.pop(chat_id, None)
                    return

                elapsed = time.monotonic() - pending["updated"]
                remaining = self.quiet_seconds - elapsed
                if remaining > 0.05:
                    self._condition.wait(timeout=remaining)
                    continue

                # Quiet window elapsed; snapshot messages and mark in_flight
                batch = list(pending["messages"].values())
                pending["messages"].clear()
                pending["in_flight"] = True

            # Process outside lock
            try:
                self._process_batch(chat_id, batch)
            finally:
                with self._condition:
                    if chat_id in self._pending:
                        if not self._pending[chat_id]["messages"]:
                            self._pending.pop(chat_id, None)
                        else:
                            self._pending[chat_id]["in_flight"] = False

    def _process_batch(self, chat_id: str, messages: list[InstagramMessage]) -> None:
        if not messages:
            return

        # Combine text from all messages in this burst
        combined_text = "\n".join(m.text.strip() for m in messages if m.text.strip())
        if not combined_text:
            for m in messages:
                self.store.mark_handled(m.message_id)
            return

        # Mark seen & start typing indicator
        try:
            self.client.send_action(chat_id, "mark_seen")
            self.client.send_action(chat_id, "typing_on")
        except Exception:
            pass

        # Retrieve conversation history & contact details
        history = self.store.get_conversation(chat_id, limit=15)
        contact = self.store.get_contact(chat_id)

        # Double check: Never reply if the last message in the thread is already mine (outgoing)
        last_msg = self.store.get_last_message(chat_id)
        if last_msg and (last_msg.get("direction") == "outgoing" or last_msg.get("sender_id") == "me"):
            logger.info(f"Last message in Instagram chat {chat_id} is already mine (outgoing). Skipping auto-reply.")
            for m in messages:
                self.store.mark_handled(m.message_id)
            return

        # Generate response
        decision = self.reply_generator(combined_text, history, contact)

        should_reply = decision.get("should_reply", True)
        reply_body = decision.get("reply", "").strip()
        needs_owner = decision.get("needs_owner", False)
        alert_reason = decision.get("owner_alert_reason", "")

        # Dispatch reply via client
        if should_reply and reply_body:
            res = self.client.send_message(chat_id, reply_body)
            if res.get("success"):
                out_msg = InstagramMessage(
                    message_id=res.get("message_id") or f"out_{uuid.uuid4().hex[:12]}",
                    chat_id=chat_id,
                    sender_id="me",
                    recipient_id=chat_id,
                    text=reply_body,
                    timestamp=time.time(),
                    direction="outgoing",
                    ai_generated=True,
                    handled=True,
                )
                self.store.save_message(out_msg)
                bus.publish("instagram.message.sent", chat_id=chat_id, text=reply_body)
            else:
                logger.error(f"Failed to send Instagram reply: {res.get('error')}")

        # If owner action is needed, record alert
        if needs_owner:
            alert_id = f"ig_alert_{uuid.uuid4().hex[:8]}"
            last_mid = messages[-1].message_id
            self.store.record_alert(
                alert_id=alert_id,
                chat_id=chat_id,
                message_id=last_mid,
                reason=alert_reason or "Instagram contact requested owner attention.",
            )
            bus.publish(
                "instagram.alert",
                alert_id=alert_id,
                chat_id=chat_id,
                reason=alert_reason,
                summary=f"Instagram message from {contact.get('username') or chat_id} needs your attention: {combined_text[:80]}",
            )

        # Mark all messages in this batch as handled
        for m in messages:
            self.store.mark_handled(m.message_id)

    def close(self) -> None:
        with self._condition:
            self.closed = True
            self._condition.notify_all()
        self.pool.shutdown(wait=False)

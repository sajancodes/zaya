"""Bounded isolated Instagram reply worker with debouncing and safe policy dispatch.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

from core.event_bus import bus
from core.execution_policy import TRUST_EXTERNAL_MESSAGE, trust_context
from services.instagram.client import InstagramClient
from services.instagram.models import InstagramMessage
from services.instagram.policy import generate_reply
from services.instagram.store import InstagramStore
from services.messaging import (
    MessagingCoordinator,
    PlatformIdentity,
    classify_urgency_fast,
    get_messaging_coordinator,
    is_conversation_ending,
)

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
        sp = str(getattr(store, "db_path", getattr(store, "path", "")) or "")
        self.coordinator = (
            MessagingCoordinator(":memory:")
            if sp == ":memory:"
            else (MessagingCoordinator(sp + ".lifecycle.db") if sp else get_messaging_coordinator())
        )
        self._lease_owner = f"ig_worker_{id(self)}"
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

        try:
            self.client.send_action(chat_id, "mark_seen")
            self.client.send_action(chat_id, "typing_on")
        except Exception:
            logger.debug("Instagram typing indicator could not be started", exc_info=True)

        token = trust_context.set(TRUST_EXTERNAL_MESSAGE)
        try:
            self._generate_and_dispatch(chat_id, messages, combined_text)
        except Exception:
            logger.exception("Instagram reply batch failed")
        finally:
            trust_context.reset(token)
            try:
                self.client.send_action(chat_id, "typing_off")
            except Exception:
                logger.debug("Instagram typing indicator could not be stopped", exc_info=True)

    def _generate_and_dispatch(self, chat_id, messages, combined_text) -> None:
        # Retrieve conversation history & contact details
        history = self.store.get_conversation(chat_id, limit=15)
        contact = self.store.get_contact(chat_id) or {}

        # Double check: Never reply if the last message in the thread is already mine (outgoing)
        last_msg = self.store.get_last_message(chat_id)
        if last_msg and (last_msg.get("direction") == "outgoing" or last_msg.get("sender_id") == "me"):
            logger.info(f"Last message in Instagram chat {chat_id} is already mine (outgoing). Skipping auto-reply.")
            for m in messages:
                self.store.mark_handled(m.message_id)
            return

        fast_urg = classify_urgency_fast(combined_text, contact)
        if fast_urg.get("notify_owner"):
            last_mid = messages[-1].message_id
            alert_id = f"ig_alert_{last_mid}"
            if self.store.record_alert(alert_id, chat_id, last_mid, fast_urg["reason"]):
                bus.publish(
                    "instagram.alert",
                    alert_id=alert_id,
                    chat_id=chat_id,
                    reason=fast_urg["reason"],
                    summary=f"Urgent Instagram message from {contact.get('username') or chat_id}: {combined_text[:80]}",
                )

        if len(history) > len(messages) and all(is_conversation_ending(m.text) for m in messages) and not fast_urg.get("notify_owner"):
            for m in messages:
                self.store.mark_handled(m.message_id)
            return

        # Generate response
        decision = self.reply_generator(combined_text, history, contact)

        should_reply = decision.get("should_reply", True)
        reply_body = decision.get("reply", "").strip()
        needs_owner = decision.get("needs_owner", False)
        alert_reason = decision.get("owner_alert_reason", "")

        # Persist review requests independently of the outbound transport result.
        if needs_owner:
            last_mid = messages[-1].message_id
            alert_id = f"ig_alert_{last_mid}"
            if self.store.record_alert(
                alert_id, chat_id, last_mid,
                alert_reason or "Instagram contact requested owner attention.",
            ):
                bus.publish(
                    "instagram.alert",
                    alert_id=alert_id,
                    chat_id=chat_id,
                    reason=alert_reason,
                    summary=f"Instagram message from {contact.get('username') or chat_id} needs your attention: {combined_text[:80]}",
                )

        if should_reply and reply_body:
            latest = self.store.get_last_message(chat_id)
            chat = self.store.get_chat(chat_id) or {}
            batch_ids = {message.message_id for message in messages}
            if (self.closed or chat.get("mode", "auto") != "auto" or not latest
                    or latest["direction"] != "incoming" or latest["message_id"] not in batch_ids):
                return
            last_msg_obj = messages[-1]
            tok = self.coordinator.acquire_lease("instagram", "default", chat_id, self._lease_owner, ttl_seconds=30.0)
            if tok is None:
                return
            try:
                self.coordinator.set_mode("instagram", "default", chat_id, "auto")
                ident = PlatformIdentity("instagram", "default", chat_id, last_msg_obj.sender_id or chat_id, last_msg_obj.message_id)
                _, rev = self.coordinator.ingest_message(ident, direction="incoming", text=combined_text)
                self.coordinator.begin_generation("instagram", "default", last_msg_obj.message_id, rev, lease_owner=self._lease_owner, fence_token=tok)
                self.coordinator.record_decision("instagram", "default", last_msg_obj.message_id, expected_revision=rev, lease_owner=self._lease_owner, fence_token=tok, should_reply=True, reply_text=reply_body)
                if not self.coordinator.begin_send("instagram", "default", last_msg_obj.message_id, expected_revision=rev, lease_owner=self._lease_owner, fence_token=tok):
                    return
                result = self.client.send_message(chat_id, reply_body)
                if result.get("success") and result.get("message_id"):
                    self.coordinator.complete_send("instagram", "default", last_msg_obj.message_id, outcome="submitted", provider_message_id=result["message_id"])
                elif result.get("success"):
                    self.coordinator.complete_send("instagram", "default", last_msg_obj.message_id, outcome="unknown")
                else:
                    self.coordinator.complete_send("instagram", "default", last_msg_obj.message_id, outcome="failed", error=str(result.get("error") or ""))
            finally:
                self.coordinator.release_lease("instagram", "default", chat_id, self._lease_owner, tok)
            if not (result.get("success") and result.get("message_id")):
                logger.warning("Instagram reply submission could not be confirmed")
                return
            self.store.save_message(InstagramMessage(
                message_id=result["message_id"],
                chat_id=chat_id,
                sender_id="me",
                recipient_id=chat_id,
                text=reply_body,
                timestamp=time.time(),
                direction="outgoing",
                ai_generated=True,
                handled=True,
            ))
            bus.publish("instagram.message.sent", chat_id=chat_id, text=reply_body)

        # Mark all messages in this batch as handled
        for m in messages:
            self.store.mark_handled(m.message_id)

    def close(self) -> None:
        with self._condition:
            self.closed = True
            self._condition.notify_all()
        self.pool.shutdown(wait=False)

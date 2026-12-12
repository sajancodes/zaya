"""Bounded isolated TikTok reply worker with debouncing and safe policy dispatch.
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
from services.messaging import (
    MessagingCoordinator,
    PlatformIdentity,
    classify_urgency_fast,
    get_messaging_coordinator,
    is_conversation_ending,
)
from services.tiktok.client import TikTokClient
from services.tiktok.models import TikTokComment, TikTokMessage
from services.tiktok.policy import generate_comment_reply, generate_reply
from services.tiktok.store import TikTokStore

logger = logging.getLogger("zaya.tiktok.handler")


class TikTokReplyWorker:
    def __init__(
        self,
        store: TikTokStore,
        client: TikTokClient,
        reply_generator: Callable = generate_reply,
        comment_reply_generator: Callable = generate_comment_reply,
        quiet_seconds: float = 2.0,
    ) -> None:
        self.store = store
        self.client = client
        self.reply_generator = reply_generator
        self.comment_reply_generator = comment_reply_generator
        self.quiet_seconds = quiet_seconds
        sp = str(getattr(store, "db_path", getattr(store, "path", "")) or "")
        self.coordinator = (
            MessagingCoordinator(":memory:")
            if sp == ":memory:"
            else (MessagingCoordinator(sp + ".lifecycle.db") if sp else get_messaging_coordinator())
        )
        self._lease_owner = f"tt_worker_{id(self)}"
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ZayaTikTok")
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._pending_chats: Dict[str, Dict[str, Any]] = {}
        self.closed = False

        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="ZayaTikTokDebounce",
            daemon=True,
        )
        self._monitor_thread.start()

    def enqueue_message(self, message: TikTokMessage) -> None:
        """Enqueue an incoming direct message for debounced processing."""
        chat_id = str(message.chat_id)

        with self._condition:
            if self.closed:
                return

            chat = self.store.get_chat(chat_id)
            mode = (chat.get("mode") if chat else "auto") or "auto"
            if mode != "auto":
                logger.info(f"TikTok chat {chat_id} is in mode '{mode}'; skipping auto-reply.")
                self.store.mark_handled(message.message_id)
                return

            pending = self._pending_chats.get(chat_id)
            if pending is None:
                pending = self._pending_chats[chat_id] = {
                    "messages": {},
                    "updated": time.monotonic(),
                    "task": None,
                }
            pending["messages"][message.message_id] = message
            pending["updated"] = time.monotonic()
            self._condition.notify_all()

    def enqueue_comment(self, comment: TikTokComment) -> None:
        """Enqueue an incoming comment for processing."""
        if self.closed:
            return
        self.pool.submit(self._process_comment, comment)

    def _monitor_loop(self) -> None:
        while True:
            with self._condition:
                if self.closed:
                    break

                now = time.monotonic()
                ready_chats = []
                next_wake = 0.5

                for chat_id, data in list(self._pending_chats.items()):
                    elapsed = now - data["updated"]
                    if elapsed >= self.quiet_seconds:
                        ready_chats.append(chat_id)
                    else:
                        remaining = self.quiet_seconds - elapsed
                        if remaining < next_wake:
                            next_wake = remaining

                for chat_id in ready_chats:
                    data = self._pending_chats[chat_id]
                    messages = list(data["messages"].values())
                    del self._pending_chats[chat_id]
                    self.pool.submit(self._process_chat, chat_id, messages)

                self._condition.wait(timeout=max(0.01, next_wake))

    def _process_chat(self, chat_id: str, messages: list[TikTokMessage]) -> None:
        """Process a batch of debounced messages for a single chat."""
        if not messages:
            return

        # Check latest chat mode
        chat = self.store.get_chat(chat_id)
        if chat and chat.get("mode", "auto") != "auto":
            for m in messages:
                self.store.mark_handled(m.message_id)
            return

        contact = self.store.get_contact(chat_id)
        history = self.store.get_conversation(chat_id, limit=20)

        # Check turn rule: last message in history must be incoming
        if history and history[-1].get("direction") == "outgoing":
            logger.info(f"Last message in TikTok chat {chat_id} is outgoing. Skipping auto-reply.")
            for m in messages:
                self.store.mark_handled(m.message_id)
            return

        combined_text = "\n".join(m.text for m in messages if m.text)
        fast_urg = classify_urgency_fast(combined_text, contact)
        if fast_urg.get("notify_owner"):
            bus.publish(
                "tiktok.owner_alert",
                chat_id=chat_id,
                reason=fast_urg["reason"],
                text=combined_text,
                reply_draft="",
            )

        if len(history) > len(messages) and all(is_conversation_ending(m.text) for m in messages) and not fast_urg.get("notify_owner"):
            for m in messages:
                self.store.mark_handled(m.message_id)
            return

        token = trust_context.set(TRUST_EXTERNAL_MESSAGE)
        try:
            decision = self.reply_generator(
                incoming_text=combined_text,
                conversation_history=history,
                contact_profile=contact,
            )
        except Exception as e:
            logger.error(f"Error executing TikTok AI reply policy: {e}", exc_info=True)
            return
        finally:
            trust_context.reset(token)

        reply_text = str(decision.get("reply") or "").strip()
        should_reply = bool(decision.get("should_reply", True))
        needs_owner = bool(decision.get("needs_owner", False))
        alert_reason = str(decision.get("owner_alert_reason") or "")

        if needs_owner:
            bus.publish(
                "tiktok.owner_alert",
                chat_id=chat_id,
                reason=alert_reason,
                text=combined_text,
                reply_draft=reply_text,
            )

        if should_reply and reply_text:
            latest = self.store.get_conversation(chat_id, limit=1)
            mode = self.store.get_chat(chat_id) or {}
            batch_ids = {message.message_id for message in messages}
            if (self.closed or mode.get("mode", "auto") != "auto" or not latest
                    or latest[-1]["message_id"] not in batch_ids or latest[-1]["direction"] != "incoming"):
                return
            last_msg_obj = messages[-1]
            tok = self.coordinator.acquire_lease("tiktok", "default", chat_id, self._lease_owner, ttl_seconds=30.0)
            if tok is None:
                return
            try:
                self.coordinator.set_mode("tiktok", "default", chat_id, "auto")
                ident = PlatformIdentity("tiktok", "default", chat_id, last_msg_obj.sender_id or chat_id, last_msg_obj.message_id)
                _, rev = self.coordinator.ingest_message(ident, direction="incoming", text=combined_text)
                self.coordinator.begin_generation("tiktok", "default", last_msg_obj.message_id, rev, lease_owner=self._lease_owner, fence_token=tok)
                self.coordinator.record_decision("tiktok", "default", last_msg_obj.message_id, expected_revision=rev, lease_owner=self._lease_owner, fence_token=tok, should_reply=True, reply_text=reply_text)
                if not self.coordinator.begin_send("tiktok", "default", last_msg_obj.message_id, expected_revision=rev, lease_owner=self._lease_owner, fence_token=tok):
                    return
                res = self.client.send_direct_message(recipient_open_id=chat_id, text=reply_text)
                if res.get("success") and res.get("message_id"):
                    self.coordinator.complete_send("tiktok", "default", last_msg_obj.message_id, outcome="submitted", provider_message_id=res["message_id"])
                elif res.get("success"):
                    self.coordinator.complete_send("tiktok", "default", last_msg_obj.message_id, outcome="unknown")
                else:
                    self.coordinator.complete_send("tiktok", "default", last_msg_obj.message_id, outcome="failed", error=str(res.get("error") or ""))
            finally:
                self.coordinator.release_lease("tiktok", "default", chat_id, self._lease_owner, tok)
            if res.get("success") and res.get("message_id"):
                out_msg = TikTokMessage(
                    message_id=res["message_id"],
                    chat_id=chat_id,
                    sender_id="me",
                    recipient_id=chat_id,
                    text=reply_text,
                    timestamp=time.time(),
                    direction="outgoing",
                    handled=True,
                    ai_generated=True,
                )
                self.store.save_message(out_msg)
                bus.publish("tiktok.reply.sent", chat_id=chat_id, text=reply_text)
            else:
                logger.warning(f"Failed to dispatch TikTok auto-reply: {res.get('error')}")

                return

        for message in messages:
            self.store.mark_handled(message.message_id)

    def _process_comment(self, comment: TikTokComment) -> None:
        """Process an incoming video comment."""
        try:
            decision = self.comment_reply_generator(
                comment_text=comment.text,
                username=comment.username,
            )
        except Exception as e:
            logger.error(f"Error generating comment reply: {e}", exc_info=True)
            return

        reply_text = str(decision.get("reply") or "").strip()
        should_reply = bool(decision.get("should_reply", True))
        needs_owner = bool(decision.get("needs_owner", False))

        if needs_owner:
            bus.publish(
                "tiktok.owner_alert",
                comment_id=comment.comment_id,
                video_id=comment.video_id,
                username=comment.username,
                reason=decision.get("owner_alert_reason"),
                text=comment.text,
            )

        if should_reply and reply_text:
            chat_id = f"comments:{comment.video_id}"
            mid = f"comment:{comment.comment_id}"
            key = ("tiktok", "default")
            coord = self.coordinator
            tok = coord.acquire_lease(*key, chat_id, self._lease_owner, ttl_seconds=30.0)
            if tok is None:
                return
            try:
                coord.set_mode(*key, chat_id, "auto")
                ident = PlatformIdentity(*key, chat_id, comment.username or chat_id, mid)
                _, rev = coord.ingest_message(ident, direction="incoming", text=comment.text)
                fence = dict(lease_owner=self._lease_owner, fence_token=tok)
                coord.begin_generation(*key, mid, rev, **fence)
                coord.record_decision(*key, mid, expected_revision=rev, should_reply=True, reply_text=reply_text, **fence)
                if not coord.begin_send(*key, mid, expected_revision=rev, **fence):
                    return
                try:
                    res = self.client.reply_to_comment(comment_id=comment.comment_id, video_id=comment.video_id, text=reply_text)
                except Exception:
                    coord.complete_send(*key, mid, outcome="unknown")
                    raise
                reply_id = res.get("reply_id") if res.get("success") else None
                coord.complete_send(*key, mid, outcome="submitted" if reply_id else "unknown", provider_message_id=reply_id)
            finally:
                coord.release_lease(*key, chat_id, self._lease_owner, tok)
            if not reply_id:
                return
            self.store.mark_comment_handled(
                comment_id=comment.comment_id,
                reply_id=reply_id,
                ai_reply=reply_text,
            )
            bus.publish("tiktok.comment.replied", comment_id=comment.comment_id, reply=reply_text)
        else:
            self.store.mark_comment_handled(comment.comment_id)

    def close(self) -> None:
        with self._condition:
            self.closed = True
            self._condition.notify_all()
        self.pool.shutdown(wait=False)

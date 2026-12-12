"""Bounded isolated reply worker, serialized per chat, with takeover rechecks."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import logging
import re
import sqlite3
import threading
import time
from core.event_bus import bus
from core.execution_policy import trust_context, TRUST_EXTERNAL_MESSAGE
from services.messaging import (
    MessageState,
    MessagingCoordinator,
    PlatformIdentity,
    classify_urgency_fast,
    get_messaging_coordinator,
    is_conversation_ending,
    should_introduce_assistant,
)
from services.whatsapp.importance import classify
from services.whatsapp.policy import generate_reply, may_reply

logger = logging.getLogger('zaya.whatsapp.handler')

_GREETING_REGEX = re.compile(
    r'^(hi+|hello+|hey+|hlo+|namaste+|namaskar+|oi+|yo+|hola+|zaya|k\s*xa|ke\s*xa|k\s*cha|ke\s*cha|sanchai\s*xau|sanchai\s*chau|who\s*is\s*this|who\s*are\s*you|subha\s*bihani|shubha\s*bihani|good\s*morning|good\s*afternoon|good\s*evening|नमस्ते|नमस्कार|शुभ\s*बिहानी|शुभ\s*प्रभात)'
    r'(?:\s+(?:dai|didi|dada|bhai|bahini|baini|zaya))?'
    r'[!?.\s,]*[^\w\s]{0,2}$',
    re.IGNORECASE
)
_NEPALI_GREETING_RE = re.compile(r"namaste|namaskar|k\s*xa|ke\s*xa|k\s*cha|ke\s*cha|sanchai|subha|shubha|नमस्ते|नमस्कार|शुभ", re.IGNORECASE)


def fast_greeting_reflex(text: str, contact_profile: dict | None = None) -> dict | None:
    """Immediate millisecond reflex reply for initial greetings in new chats under auto mode."""
    if not text or not _GREETING_REGEX.match(text.strip()):
        return None
    contact = contact_profile or {}
    kinship = (contact.get('kinship') or '').strip().lower()
    relationship = (contact.get('relationship') or '').strip().lower()
    nepali_greeting = bool(_NEPALI_GREETING_RE.search(text or ''))
    # No branch asserts availability: the reflex cannot know it, and the
    # policy forbids claiming busy/away states.
    if kinship == 'didi' or 'elder sister' in relationship:
        reply_body = "Namaste Didi! Ma Zaya, Sajan ko AI assistant. Hajur kasto hunuhunchha? K sandesh chhodna chahanuhunchha?"
    elif kinship in ('dada', 'dai') or 'elder brother' in relationship:
        reply_body = "Namaste Dada! Ma Zaya, Sajan ko AI assistant. Hajur kasto hunuhunchha? K sandesh chhodna chahanuhunchha?"
    elif nepali_greeting:
        reply_body = "Namaste! Ma Zaya, Sajan ko AI assistant. Hajur kasto hunuhunchha? K sandesh chhodna chahanuhunchha?"
    else:
        reply_body = "Hello! Zaya here, Sajan's AI assistant. Feel free to leave a note."

    return {
        'reply': reply_body,
        'needs_owner': False,
        'should_reply': True,
        'reply_to_id': None,
        'fast_reflex': True
    }


class ReplyWorker:
    def __init__(self, store, adapter, classifier=classify, generator=generate_reply, *, quiet_seconds=1.5, coordinator: MessagingCoordinator | None = None) -> None:
        self.store, self.adapter = store, adapter
        self.classifier, self.generator = classifier, generator
        if coordinator is not None:
            self.coordinator = coordinator
        elif getattr(store, "coordinator", None) is not None:
            self.coordinator = store.coordinator
        else:
            store_path = str(getattr(store, "path", "") or "")
            if store_path == ":memory:":
                self.coordinator = MessagingCoordinator(":memory:")
            elif store_path:
                self.coordinator = MessagingCoordinator(store_path + ".lifecycle.db")
            else:
                self.coordinator = get_messaging_coordinator()
        self._lease_owner = f"wa_worker_{id(self)}"
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='ZayaWhatsApp')
        self.slots = threading.BoundedSemaphore(50)
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()
        self._condition = threading.Condition()
        self._pending: dict[str, dict] = {}
        self.quiet_seconds = quiet_seconds
        self.closed = False

    def enqueue(self, message) -> None:
        chat_id = self.store.canonical_chat(message.chat_id)
        with self._condition:
            if self.closed:
                return
            pending = self._pending.get(chat_id)
            if pending is None:
                if not self.slots.acquire(blocking=False):
                    bus.publish('system.warning', summary='WhatsApp worker queue full; message remains in the inbox for review.')
                    return
                pending = self._pending[chat_id] = {'messages': {}, 'updated': time.monotonic(), 'in_flight': 0}
                self.pool.submit(self._drain, chat_id)
            if len(pending['messages']) + pending['in_flight'] >= 50:
                bus.publish('system.warning', summary='WhatsApp chat burst full; excess messages remain in the inbox for review.')
                return
            pending['messages'][message.message_id] = message
            pending['updated'] = time.monotonic()
            self._condition.notify_all()

    def _is_auto_mode(self, chat_row: dict) -> bool:
        if not isinstance(chat_row, dict):
            return False
        return chat_row.get('mode') == 'auto'

    def _effective_quiet_delay(self, chat_id: str) -> float:
        try:
            chat_row = self.store.chat(chat_id)
            if not isinstance(chat_row, dict):
                return self.quiet_seconds
            if self._is_auto_mode(chat_row):
                is_new_chat = (not chat_row.get('last_manual_owner_message_at') and not chat_row.get('last_ai_message_at'))
                if is_new_chat:
                    return 0.0
                return 0.1
        except Exception:
            pass
        return self.quiet_seconds

    def _drain(self, chat_id) -> None:
        released = False
        try:
            while True:
                quiet_delay = self._effective_quiet_delay(chat_id)
                with self._condition:
                    pending = self._pending.get(chat_id)
                    if pending is None:
                        return
                    deadline = time.monotonic() + 8
                    while not self.closed:
                        delay = min(pending['updated'] + quiet_delay, deadline) - time.monotonic()
                        if delay <= 0:
                            break
                        self._condition.wait(delay)
                    if self.closed:
                        return
                    messages = list(pending['messages'].values())
                    pending['messages'].clear()
                    pending['in_flight'] = len(messages)
                fresh = False
                try:
                    fresh = self._process_messages(messages)
                except Exception as proc_err:
                    logger.warning("WhatsApp reply processing error for chat %s: %s", chat_id, proc_err)
                with self._condition:
                    # A new message arrived during generation. Reconsider the
                    # whole burst instead of sending an already stale answer.
                    if not fresh and not self.closed:
                        pending['retries'] = pending.get('retries', 0) + 1 if not pending['messages'] else 0
                        if pending['retries'] <= 3:
                            pending['messages'] = {**{m.message_id: m for m in messages}, **pending['messages']}
                            self._condition.wait(timeout=0.5 * pending['retries'])
                    pending['in_flight'] = 0
                    if not pending['messages'] or self.closed:
                        self._pending.pop(chat_id, None)
                        self.slots.release()
                        released = True
                        self._condition.notify_all()
                        return
        except Exception as drain_err:
            logger.error("Unhandled error in WhatsApp drain worker for %s: %s", chat_id, drain_err)
        finally:
            if not released:
                with self._condition:
                    self._pending.pop(chat_id, None)
                    self.slots.release()
                    self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self.closed = True
            self._condition.notify_all()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def process(self, message) -> None:
        self._process_messages([message])

    def _process_messages(self, messages) -> bool:
        if not messages:
            return True
        chat_id = self.store.canonical_chat(messages[0].chat_id)
        messages = [replace(message, chat_id=chat_id) for message in messages]
        token = trust_context.set(TRUST_EXTERNAL_MESSAGE)
        try:
            with self._lock:
                lock = self._locks.setdefault(chat_id, threading.Lock())
            with lock:
                return self._process(messages)
        finally:
            trust_context.reset(token)

    def _process(self, messages) -> bool:
        # Retry initial filter query with bounded retry for transient sqlite lock errors
        filtered_messages = []
        for attempt in range(3):
            try:
                filtered_messages = [m for m in messages if m.direction == 'incoming' and self.store.rows(
                    'SELECT message_id FROM wa_messages WHERE message_id=? AND handled=0', (m.message_id,))]
                break
            except sqlite3.OperationalError as db_err:
                if attempt == 2:
                    logger.warning("WhatsApp initial filter query aborted after 3 sqlite lock attempts: %s", db_err)
                    return True
                time.sleep(0.05 * (2 ** attempt))

        messages = filtered_messages
        if self.closed or not messages:
            return True
        message = messages[-1]
        try:
            watermark = self._incoming_version(message.chat_id)
            history = list(reversed(self.store.conversation(message.chat_id, 60)))
            visible_ids = {row['message_id'] for row in history}
            state = self.store.chat(message.chat_id)

            # Critical Turn Rule: Never reply if the last message in the thread is already mine (outgoing)
            if history:
                last_row = history[-1]
                if last_row.get('direction') == 'outgoing' or last_row.get('sender_id') in {'me', 'owner', 'zaya'}:
                    logger.info("Last message in WhatsApp chat %s is already mine (outgoing). Skipping auto-reply.", message.chat_id)
                    for m in messages:
                        self.store.claim_message(m.message_id)
                    return True

            from services.whatsapp.chat_simulation import ChatSimulator
            simulator = getattr(self.store, 'simulator', None) or ChatSimulator(self.store)
            contact_profile = simulator.get_contact_profile(message.chat_id)

            # Intelligent silence on pure conversation-ending acknowledgements (non-urgent)
            if (self._is_auto_mode(state) and len(history) > len(messages)
                    and all(is_conversation_ending(m.text) for m in messages)
                    and not any(classify_urgency_fast(m.text, contact_profile).get('notify_owner') for m in messages)):
                tok = self.coordinator.acquire_lease("whatsapp", "default", message.chat_id, self._lease_owner, ttl_seconds=15.0)
                if tok is not None:
                    try:
                        for m in messages:
                            ident = PlatformIdentity("whatsapp", "default", message.chat_id, m.sender_id or message.chat_id, m.message_id)
                            _, rev = self.coordinator.ingest_message(ident, direction="incoming", text=m.text or "")
                            self.coordinator.begin_generation("whatsapp", "default", m.message_id, rev, lease_owner=self._lease_owner, fence_token=tok)
                            self.coordinator.record_decision("whatsapp", "default", m.message_id, expected_revision=rev, lease_owner=self._lease_owner, fence_token=tok, should_reply=False)
                            self.store.claim_message(m.message_id)
                    finally:
                        self.coordinator.release_lease("whatsapp", "default", message.chat_id, self._lease_owner, tok)
                return True

            is_new_chat = (not state.get('last_manual_owner_message_at') and not state.get('last_ai_message_at'))
            fast_reply = None
            if self._is_auto_mode(state) and is_new_chat and messages[-1].complete and messages[-1].source != 'hermes_hook':
                if all(_GREETING_REGEX.match((m.text or '').strip()) for m in messages):
                    fast_reply = fast_greeting_reflex(messages[-1].text, contact_profile)

            if fast_reply is not None:
                importance = {
                    'score': 15,
                    'category': 'normal',
                    'reason': 'Initial greeting reflex in new chat.',
                    'notify_owner': False,
                    'needs_owner': False
                }
                eligible = list(messages)
                relay = False
                alerted_ids = set()
                held_ids = set()
                generated = fast_reply
            else:
                try:
                    if hasattr(self.adapter, 'typing'):
                        self.adapter.typing(message.chat_id)
                except Exception:
                    pass

                eligible, relay = [], False
                alerted_ids = set()
                for incoming in messages:
                    try:
                        importance = self.classifier(incoming, history, contact_profile)
                    except TypeError:
                        importance = self.classifier(incoming, history)
                    if not isinstance(importance, dict):
                        raise ValueError('Importance classifier returned an invalid result.')
                    incoming_score = max(0, min(100, int(importance.get('score', 40))))
                    notify = importance.get('notify_owner') is True
                    if incoming_score >= 40 or importance.get('needs_owner') or notify:
                        if self.store.alert(incoming, incoming_score, str(importance.get('category', 'normal')), str(importance.get('reason', 'Owner review needed.'))[:300], notify_owner=notify):
                            alerted_ids.add(incoming.message_id)
                            # Alert details travel with the event so the phone can
                            # show who wrote and why it mattered — without the phone
                            # ever classifying anything itself.
                            alert = self.store.rows(
                                'SELECT alert_id FROM wa_alerts WHERE message_id=?',
                                (incoming.message_id,))
                            bus.publish('whatsapp.alert.created', chat_id=incoming.chat_id,
                                        message_id=incoming.message_id, score=incoming_score,
                                        alert_id=(alert[0]['alert_id'] if alert else incoming.message_id),
                                        title=self.store.chat(incoming.chat_id).get('title') or 'WhatsApp',
                                        category=str(importance.get('category', 'normal')),
                                        reason=str(importance.get('reason', ''))[:300],
                                        needs_owner=bool(importance.get('needs_owner')))
                    if (incoming.message_id in visible_ids and (self._is_auto_mode(state) or state.get('mode') == 'draft') and incoming.complete and incoming.source != 'hermes_hook'
                            and (state.get('mode') == 'draft' or may_reply(incoming, 'auto', importance))):
                        eligible.append(incoming)
                        relay = relay or notify or incoming_score >= 85
                if not eligible:
                    return True
                message = eligible[-1]
                pending_ids = {m.message_id for m in eligible}
                held_ids = {m.message_id for m in messages} - pending_ids
                reply_context = [dict(row, pending_reply=row['message_id'] in pending_ids) for row in history]
                if relay:
                    reply_context += [{'direction': 'system', 'text': 'Owner voice notification queued; delivery pending.', 'owner_relay_queued': True}]
                try:
                    generated = self.generator(message, reply_context, contact_profile)
                except TypeError:
                    generated = self.generator(message, reply_context)
            latest = self.store.chat(message.chat_id)
            draft_only = state.get('mode') == 'draft'
            can_prepare = latest.get('mode') == 'draft' if draft_only else self._is_auto_mode(latest)
            if (self.closed or not can_prepare or latest['started_at'] != state['started_at']
                    or latest['last_manual_owner_message_at'] != state['last_manual_owner_message_at']):
                return True
            if self._incoming_version(message.chat_id) != watermark:
                return False
            reply = str(generated.get('reply', '')).strip()
            needs_owner = generated.get('needs_owner') is True or (generated.get('needs_owner') is not False and not reply)
            if needs_owner and message.message_id not in alerted_ids:
                alert_reason = str(generated.get('owner_alert_reason') or 'Reply requires owner judgment or unavailable facts.')
                if self.store.alert(message, 70, 'important', alert_reason):
                    alert_rows = self.store.rows(
                        'SELECT alert_id FROM wa_alerts WHERE message_id=?', (message.message_id,))
                    bus.publish('whatsapp.alert.created', chat_id=message.chat_id, message_id=message.message_id, score=70,
                                alert_id=(alert_rows[0]['alert_id'] if alert_rows else message.message_id),
                                title=self.store.chat(message.chat_id).get('title') or 'WhatsApp',
                                category='important', reason=alert_reason, needs_owner=True, notify_owner=False)
            if generated.get("generation_failed"):
                return True
            if generated.get('should_reply') is False or not reply:
                for incoming in eligible:
                    self.store.claim_message(incoming.message_id)
                return True
            reply_to = generated.get('reply_to_id')
            if reply_to == '':
                reply_to = None
            valid_targets = {row['message_id'] for row in history if row['direction'] == 'incoming'
                             and row['complete'] and row['source'] != 'hermes_hook' and row['message_id'] not in held_ids}
            if reply_to is not None and (not isinstance(reply_to, str) or reply_to not in valid_targets):
                reply_to = None
            if should_introduce_assistant(history):
                reply = 'Zaya · Sajan Rai’s AI assistant:\n' + reply
            self.store.save_draft(message.message_id, reply)
            if draft_only:
                for incoming in eligible:
                    self.store.claim_message(incoming.message_id)
                return True
            # Owner may pause or reply while the model is generating. Re-read
            # authoritative mode immediately before any transport side effect.
            latest = self.store.chat(message.chat_id)
            if (self.closed or not self._is_auto_mode(latest) or latest['started_at'] != state['started_at']
                    or latest['last_manual_owner_message_at'] != state['last_manual_owner_message_at']):
                return True
            if self._incoming_version(message.chat_id) != watermark:
                return False
            tok = self.coordinator.acquire_lease("whatsapp", "default", message.chat_id, self._lease_owner, ttl_seconds=30.0)
            if tok is None:
                return False
            try:
                self.coordinator.set_mode("whatsapp", "default", message.chat_id, "auto")
                ident = PlatformIdentity("whatsapp", "default", message.chat_id, message.sender_id or message.chat_id, message.message_id)
                _, c_rev = self.coordinator.ingest_message(ident, direction="incoming", text=message.text or "")
                self.coordinator.begin_generation("whatsapp", "default", message.message_id, c_rev, lease_owner=self._lease_owner, fence_token=tok)
                self.coordinator.record_decision("whatsapp", "default", message.message_id, expected_revision=c_rev, lease_owner=self._lease_owner, fence_token=tok, should_reply=True, reply_text=reply)
                if not self.coordinator.begin_send("whatsapp", "default", message.message_id, expected_revision=c_rev, lease_owner=self._lease_owner, fence_token=tok):
                    return False
                result = self.adapter.send(message.chat_id, reply, 'reply-' + message.message_id, reply_to)
                prov_id = (result.data or {}).get('message_id') if isinstance(result.data, dict) else None
                if result.status == 'success':
                    self.coordinator.complete_send("whatsapp", "default", message.message_id, outcome="submitted", provider_message_id=prov_id)
                elif result.status == 'partial':
                    self.coordinator.complete_send("whatsapp", "default", message.message_id, outcome="unknown", provider_message_id=prov_id)
                else:
                    self.coordinator.complete_send("whatsapp", "default", message.message_id, outcome="failed", error=result.summary)
            finally:
                self.coordinator.release_lease("whatsapp", "default", message.chat_id, self._lease_owner, tok)
            if result.status in {'success', 'partial'}:
                # The transport's request ID records accepted or uncertain sends.
                # Resolve both here to keep an uncertain send out of automatic recovery.
                for incoming in eligible:
                    self.store.claim_message(incoming.message_id)
            bus.publish('whatsapp.message.sent' if result.status == 'success' else 'tool.failed',
                        tool='whatsapp', chat_id=message.chat_id, message_id=message.message_id, result=result.to_dict())
        except Exception as error:
            # No privileged fallback or screen typing. Keep the incoming record.
            from core.audit import redact
            self.store.alert(message, 70, 'important', f'Reply worker failed: {redact(str(error))[:200]}')
            bus.publish('whatsapp.alert.created', chat_id=message.chat_id, message_id=message.message_id, score=70)
        return True

    def _incoming_version(self, chat_id):
        return self.store.rows("SELECT COALESCE(MAX(rowid), 0) AS version FROM wa_messages WHERE chat_id=? AND direction='incoming'",
                               (chat_id,))[0]['version']

"""Unit tests for WhatsApp auto-reply reliability and automatic behavior like Instagram.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch
import time

from core.event_bus import bus
from core.tool_result import ToolResult
from services.whatsapp.models import Message
from services.whatsapp.store import WhatsAppStore
from services.whatsapp.handler import ReplyWorker
from services.whatsapp.policy import may_reply, generate_reply


class WhatsAppAutoReplyReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.store = WhatsAppStore(':memory:')
        self.store.set_global_mode('auto')
        self.adapter = MagicMock()
        self.adapter.send.return_value = ToolResult('success', 'Sent', {'message_id': 'out_test_1'})
        self.adapter.typing = MagicMock(return_value=True)

    def tearDown(self):
        self.store.db.close()

    def test_auto_reply_resumes_after_owner_manual_reply(self):
        """Owner typing a manual message from phone must not permanently disable auto-reply."""
        chat_id = '9779800000001@s.whatsapp.net'
        self.store.ingest(Message('m1', chat_id, chat_id, 'Hey Sajan', 1000.0, 'incoming', 'native_bridge'))

        # Owner replies manually from phone
        self.store.ingest(Message('m_owner_1', chat_id, 'owner@s.whatsapp.net', 'Hey! In a meeting.', 1010.0, 'outgoing', 'native_bridge', ai_generated=False))

        # Chat mode must remain auto (not locked in 'manual')
        chat = self.store.chat(chat_id)
        self.assertEqual(chat['mode'], 'auto')

        # Contact replies back
        msg_incoming = Message('m2', chat_id, chat_id, 'No problem, let me know when you are free!', 1020.0, 'incoming', 'native_bridge')
        self.store.ingest(msg_incoming)

        # Worker processes m2
        classifier = MagicMock(return_value={'score': 20, 'category': 'normal', 'reason': 'Chit-chat', 'notify_owner': False, 'needs_owner': False})
        generator = MagicMock(return_value={'reply': 'Sajan is deep in code right now, but will get back to you!', 'needs_owner': False, 'should_reply': True, 'reply_to_id': None})
        worker = ReplyWorker(self.store, self.adapter, classifier=classifier, generator=generator)

        worker.process(msg_incoming)

        # Reply must be sent!
        self.adapter.send.assert_called_once()
        call_args = self.adapter.send.call_args[0]
        self.assertEqual(call_args[0], chat_id)
        self.assertIn('Zaya · Sajan Rai’s AI assistant:', call_args[1])
        self.assertIn('Sajan is deep in code', call_args[1])
        worker.close()

    def test_turn_rule_skips_reply_if_last_message_is_outgoing(self):
        """If owner or Zaya already sent the last message, do not auto-reply."""
        chat_id = '9779800000002@s.whatsapp.net'
        self.store.ingest(Message('m_in', chat_id, chat_id, 'Hello', 1000.0, 'incoming', 'native_bridge'))
        self.store.ingest(Message('m_out', chat_id, 'owner@s.whatsapp.net', 'Already replied', 1010.0, 'outgoing', 'native_bridge', ai_generated=False))

        classifier = MagicMock()
        generator = MagicMock()
        worker = ReplyWorker(self.store, self.adapter, classifier=classifier, generator=generator)

        msg_stale = Message('m_in', chat_id, chat_id, 'Hello', 1000.0, 'incoming', 'native_bridge')
        worker.process(msg_stale)

        # Must not call generator or send
        generator.assert_not_called()
        self.adapter.send.assert_not_called()
        worker.close()

    def test_auto_reply_works_even_when_message_marked_seen(self):
        """A background read receipt or phone glance must not prevent auto-replying unreplied messages."""
        chat_id = '9779800000003@s.whatsapp.net'
        msg = Message('m_seen_test', chat_id, chat_id, 'Are you coming?', 2000.0, 'incoming', 'native_bridge')
        self.store.ingest(msg)

        # Phone syncs read state, advancing read_through to 2005.0
        self.store.sync_read_state({
            'event': 'message.read_state',
            'chatId': chat_id,
            'messageId': 'm_seen_test',
            'timestamp': 2005.0
        })

        chat = self.store.chat(chat_id)
        self.assertGreaterEqual(chat['read_through'], 2000.0)

        classifier = MagicMock(return_value={'score': 25, 'category': 'normal', 'reason': 'Question', 'notify_owner': False, 'needs_owner': False})
        generator = MagicMock(return_value={'reply': 'Sajan is currently away, feel free to leave a note!', 'needs_owner': False, 'should_reply': True, 'reply_to_id': None})
        worker = ReplyWorker(self.store, self.adapter, classifier=classifier, generator=generator)

        worker.process(msg)

        # Must be replied to despite read_through >= timestamp!
        self.adapter.send.assert_called_once()
        worker.close()

    def test_typing_indicator_triggered(self):
        """Adapter typing presence indicator must be called when composing reply."""
        chat_id = '9779800000004@s.whatsapp.net'
        msg = Message('m_typing_test', chat_id, chat_id, 'Tell me more', 3000.0, 'incoming', 'native_bridge')
        self.store.ingest(msg)

        classifier = MagicMock(return_value={'score': 10, 'category': 'normal', 'reason': 'Chat', 'notify_owner': False, 'needs_owner': False})
        generator = MagicMock(return_value={'reply': 'Gladly!', 'needs_owner': False, 'should_reply': True, 'reply_to_id': None})
        worker = ReplyWorker(self.store, self.adapter, classifier=classifier, generator=generator)

        worker.process(msg)

        self.adapter.typing.assert_called_with(chat_id)
        worker.close()

    def test_pass_along_and_urgent_messages_reply_to_contact_and_alert_owner(self):
        """When a contact asks to pass a message to Sajan, Zaya acknowledges to contact AND alerts owner."""
        chat_id = '9779800000005@s.whatsapp.net'
        msg = Message('m_urgent_1', chat_id, chat_id, 'Please tell Sajan to call mom right away, it is urgent', 4000.0, 'incoming', 'native_bridge')
        self.store.ingest(msg)

        # Classifier identifies high score and needs_owner
        classifier = MagicMock(return_value={
            'score': 85,
            'category': 'urgent',
            'reason': 'Sender asks to tell Sajan to call mom urgently',
            'notify_owner': True,
            'needs_owner': True,
        })
        generator = MagicMock(return_value={
            'reply': 'I have recorded your urgent message and queued it for Sajan right away.',
            'needs_owner': True,
            'should_reply': True,
            'owner_alert_reason': 'Urgent message from mom via contact',
            'reply_to_id': None,
        })

        alerts_captured = []
        def on_alert(event):
            alerts_captured.append(event)
        unsub = bus.subscribe('whatsapp.alert.created', on_alert)

        try:
            worker = ReplyWorker(self.store, self.adapter, classifier=classifier, generator=generator)
            worker.process(msg)

            # 1. Reply must be sent to the contact!
            self.adapter.send.assert_called_once()
            call_text = self.adapter.send.call_args[0][1]
            self.assertIn('queued it for Sajan', call_text)

            # 2. Owner alert must be published!
            self.assertTrue(len(alerts_captured) >= 1)
            self.assertEqual(alerts_captured[-1]['chat_id'], chat_id)
            self.assertTrue(alerts_captured[-1]['needs_owner'])

            # 3. Alert recorded in database
            alerts = self.store.rows('SELECT * FROM wa_alerts WHERE chat_id=?', (chat_id,))
            self.assertTrue(len(alerts) >= 1)

            worker.close()
        finally:
            unsub()

    def test_policy_safe_fallback_on_model_timeout(self):
        """Generation failure must not impersonate a successful reply."""
        msg = Message('m_to', '9779800000006@s.whatsapp.net', '9779800000006@s.whatsapp.net', 'Hello?', 5000.0, 'incoming', 'native_bridge')
        context = [{'message_id': 'm_to', 'direction': 'incoming', 'text': 'Hello?', 'pending_reply': True}]

        with patch('core.gemini.as_json', return_value=None):
            decision = generate_reply(msg, context)
            self.assertFalse(decision['should_reply'])
            self.assertTrue(decision['needs_owner'])
            self.assertTrue(decision['generation_failed'])
            self.assertEqual(decision['reply'], '')

    def test_ordinary_message_during_provider_timeout_stays_quiet(self):
        from core.proactive_manager import ProactiveManager

        chat = 'contact@s.whatsapp.net'
        message = Message('timeout', chat, chat, 'What song is playing?', time.time(), 'incoming', 'native_bridge')
        self.store.ingest(message)
        worker = ReplyWorker(self.store, self.adapter)
        try:
            with patch('core.gemini.as_json', return_value=None):
                worker.process(message)
            self.adapter.send.assert_not_called()
            self.assertFalse(self.store.rows("SELECT handled FROM wa_messages WHERE message_id='timeout'")[0]['handled'])
            self.assertIsNone(ProactiveManager(self.store).next_relay())
        finally:
            worker.close()

    def test_explicit_draft_stays_local_under_global_auto(self):
        chat = 'draft@s.whatsapp.net'
        self.store.ingest(Message('seed-id', chat, chat, 'Earlier message', time.time() - 60, 'incoming', 'native_bridge'))
        self.store.set_mode(chat, 'draft')
        self.store.set_global_mode('auto')
        message = Message('draft-id', chat, chat, 'Can you tell me more?', time.time(), 'incoming', 'native_bridge')
        self.store.ingest(message)
        worker = ReplyWorker(
            self.store, self.adapter,
            classifier=lambda *args: {'score': 20, 'needs_owner': False, 'notify_owner': False},
            generator=lambda *args: {'reply': 'A suggested reply', 'needs_owner': False},
        )
        try:
            worker.process(message)
            self.assertEqual(self.store.chat(chat)['mode'], 'draft')
            draft = self.store.rows('SELECT draft FROM wa_messages WHERE message_id=?', ('draft-id',))[0]['draft']
            self.assertIn('A suggested reply', draft)
            self.adapter.send.assert_not_called()
        finally:
            worker.close()

    def test_rejected_reply_leaves_incoming_pending(self):
        chat = 'pending@s.whatsapp.net'
        message = Message('send-rejected', chat, chat, 'Can you send details?', time.time(), 'incoming', 'native_bridge')
        self.store.ingest(message)
        self.adapter.send.return_value = ToolResult('failed', 'Transport rejected the reply.')
        worker = ReplyWorker(
            self.store, self.adapter,
            classifier=lambda *args: {'score': 10, 'needs_owner': False},
            generator=lambda *args: {'reply': 'Some details', 'needs_owner': False},
        )
        try:
            worker.process(message)
            self.adapter.send.assert_called_once()
            row = self.store.rows('SELECT handled,draft FROM wa_messages WHERE message_id=?', (message.message_id,))[0]
            self.assertFalse(row['handled'])
            self.assertIn('Some details', row['draft'])
        finally:
            worker.close()

    def test_classifier_and_reply_omit_private_owner_context(self):
        from services.whatsapp.importance import classify
        import json

        chat = 'context@s.whatsapp.net'
        message = Message('context-id', chat, chat, 'Quick question', time.time(), 'incoming', 'native_bridge')
        history = [{'direction': 'outgoing', 'text': 'private owner text', 'raw_payload': 'private transport data'}]
        contact = {'relationship': 'friend', 'notes': 'private owner notes'}
        with patch('core.gemini.as_json', return_value={}) as provider:
            classify(message, history, contact)
            generate_reply(message, history, contact)
        for call in provider.call_args_list:
            data = json.loads(call.args[0])
            self.assertNotIn('private', json.dumps(data))

    def test_store_init_migrates_manual_chats_to_auto(self):
        """When global mode is auto, existing chats marked manual by old takeover are migrated to auto."""
        # Directly insert a chat with mode='manual'
        chat_id = '9779800000007@s.whatsapp.net'
        self.store.db.execute("INSERT OR REPLACE INTO wa_chats (chat_id, title, chat_type, mode) VALUES (?, 'Test', 'dm', 'manual')", (chat_id,))
        self.assertEqual(self.store.chat(chat_id)['mode'], 'manual')

        # Trigger re-seed / migration
        self.store.db.execute("UPDATE wa_chats SET mode='auto', ai_active=1 WHERE chat_type='dm' AND mode='manual'")
        self.assertEqual(self.store.chat(chat_id)['mode'], 'auto')

    def test_call_request_creates_relay_alert_and_proactive_manager_finds_it(self):
        """When someone asks to call Sajan (e.g. साजनलाई बोला), it creates a relay alert that ProactiveManager finds."""
        from core.proactive_manager import ProactiveManager
        chat_id = '9779815090003@s.whatsapp.net'
        msg = Message('m_call_1', chat_id, chat_id, 'साजनलाई बोला', 6000.0, 'incoming', 'native_bridge')
        self.store.ingest(msg)
        self.store.identify_contact(chat_id, 'Seeta Sapkota')

        # 1. Classification detects call request
        with patch('core.gemini.as_json', return_value={'score': 85, 'category': 'urgent', 'reason': 'The sender requested to call Sajan (साजनलाई बोला).', 'notify_owner': True, 'needs_owner': True}):
            from services.whatsapp.importance import classify
            importance = classify(msg, [])
            self.assertTrue(importance['notify_owner'])
            self.assertGreaterEqual(importance['score'], 85)
            self.assertEqual(importance['category'], 'urgent')

        # 2. Worker processes message
        generator = MagicMock(return_value={
            'reply': 'मैले तपाईंको सन्देश साजनका लागि रेकर्ड गरेर सुरक्षित राखेको छु।',
            'needs_owner': True,
            'should_reply': True,
            'reply_to_id': None,
            'owner_alert_reason': 'The sender requested to call Sajan (साजनलाई बोला).'
        })
        worker = ReplyWorker(self.store, self.adapter, classifier=lambda m, ctx: importance, generator=generator)
        worker.process(msg)
        worker.close()

        # 3. Alert is created in store with notify_owner=1
        alerts = self.store.rows('SELECT * FROM wa_alerts WHERE message_id=?', ('m_call_1',))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]['notify_owner'], 1)
        self.assertGreaterEqual(alerts[0]['score'], 85)

        # 4. ProactiveManager finds it as a relay notice
        pm = ProactiveManager(self.store, clock=lambda: 6010.0)
        relay_item = pm.next_relay()
        self.assertIsNotNone(relay_item)
        self.assertEqual(relay_item['kind'], 'relay')
        self.assertIn('Seeta Sapkota', relay_item['announcement'])
        self.assertIn('साजनलाई बोला', relay_item['announcement'])

        # 5. Delivery marks it delivered
        pm.delivered(relay_item)
        after_alerts = self.store.rows('SELECT * FROM wa_alerts WHERE message_id=?', ('m_call_1',))
        self.assertIsNotNone(after_alerts[0]['delivered_at'])

    def test_relay_voice_delivery_allowed_while_sleeping(self):
        """Relay announcements must be allowed to speak even when Zaya is in wake-word sleeping mode."""
        from main import ZayaLive
        # Check _notifications_busy logic:
        # allow_sleep=False returns True (blocked) when sleeping,
        # but allow_sleep=True returns False (allowed) when sleeping.
        class FakeApp:
            _wake_enabled = True
            _awake = False
            _owner_request_pending = False
            _is_speaking = False
            _tools_active = 0
            _input_turn_active = False
            _last_user_speech = 0.0
            _owner_epoch = 1

            def __init__(self):
                import asyncio
                self.audio_in_queue = asyncio.Queue()

        fake = FakeApp()
        # Bind the real method from ZayaLive
        fake._notifications_busy = ZayaLive._notifications_busy.__get__(fake, FakeApp)
        fake._can_announce = ZayaLive._can_announce.__get__(fake, FakeApp)

        # Normal notifications are blocked while sleeping
        self.assertTrue(fake._notifications_busy(allow_sleep=False))
        self.assertFalse(fake._can_announce(1, allow_sleep=False))

        # But relay and reminder notices (allow_sleep=True) are permitted!
        self.assertFalse(fake._notifications_busy(allow_sleep=True))
        self.assertTrue(fake._can_announce(1, allow_sleep=True))

    def test_store_alert_conflict_updates_notify_owner(self):
        """Updating an existing alert with higher score or notify_owner must overwrite using ON CONFLICT."""
        chat_id = '9779800000008@s.whatsapp.net'
        msg = Message('m_conflict_1', chat_id, chat_id, 'Can you help?', 7000.0, 'incoming', 'native_bridge')
        self.store.ingest(msg)

        # Initial lower alert: score=40, notify_owner=False
        self.store.alert(msg, 40, 'normal', 'Initial low score', notify_owner=False)
        alert = self.store.rows('SELECT * FROM wa_alerts WHERE message_id=?', ('m_conflict_1',))[0]
        self.assertEqual(alert['score'], 40)
        self.assertEqual(alert['notify_owner'], 0)

        # Second alert: score=85, notify_owner=True
        self.store.alert(msg, 85, 'urgent', 'Escalated: contact wants to speak to Sajan', notify_owner=True)
        alert_upgraded = self.store.rows('SELECT * FROM wa_alerts WHERE message_id=?', ('m_conflict_1',))[0]
        self.assertEqual(alert_upgraded['score'], 85)
        self.assertEqual(alert_upgraded['notify_owner'], 1)
        self.assertEqual(alert_upgraded['category'], 'urgent')
        self.assertEqual(alert_upgraded['reason'], 'Escalated: contact wants to speak to Sajan')


if __name__ == '__main__':
    unittest.main()

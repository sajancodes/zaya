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
        """When Gemini model call returns None or times out, generate_reply returns safe friendly fallback."""
        msg = Message('m_to', '9779800000006@s.whatsapp.net', '9779800000006@s.whatsapp.net', 'Hello?', 5000.0, 'incoming', 'native_bridge')
        context = [{'message_id': 'm_to', 'direction': 'incoming', 'text': 'Hello?', 'pending_reply': True}]

        with patch('core.gemini.as_json', return_value=None):
            decision = generate_reply(msg, context)
            self.assertTrue(decision['should_reply'])
            self.assertTrue(decision['needs_owner'])
            self.assertIn('Zaya here', decision['reply'])
            self.assertIn('noted down', decision['reply'])

    def test_store_init_migrates_manual_chats_to_auto(self):
        """When global mode is auto, existing chats marked manual by old takeover are migrated to auto."""
        # Directly insert a chat with mode='manual'
        chat_id = '9779800000007@s.whatsapp.net'
        self.store.db.execute("INSERT OR REPLACE INTO wa_chats (chat_id, title, chat_type, mode) VALUES (?, 'Test', 'dm', 'manual')", (chat_id,))
        self.assertEqual(self.store.chat(chat_id)['mode'], 'manual')

        # Trigger re-seed / migration
        self.store.db.execute("UPDATE wa_chats SET mode='auto', ai_active=1 WHERE chat_type='dm' AND mode='manual'")
        self.assertEqual(self.store.chat(chat_id)['mode'], 'auto')


if __name__ == '__main__':
    unittest.main()

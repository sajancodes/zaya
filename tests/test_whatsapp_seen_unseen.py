import unittest
import time
from services.whatsapp.store import WhatsAppStore
from services.whatsapp.service import WhatsAppService
from services.whatsapp.models import Message
from core.proactive_manager import ProactiveManager

class WhatsAppSeenUnseenTests(unittest.TestCase):
    def setUp(self):
        self.store = WhatsAppStore(':memory:')
        self.service = WhatsAppService(self.store)

    def tearDown(self):
        self.store.db.close()

    def test_message_ingestion_seen_state(self):
        # 1. Incoming message arrives initially unseen
        msg1 = Message('m1', '101@s.whatsapp.net', '101@s.whatsapp.net', 'Hey there', 1000.0, 'incoming')
        self.store.ingest(msg1)
        row1 = self.store.rows('SELECT * FROM wa_messages WHERE message_id=?', ('m1',))[0]
        self.assertIsNone(row1['seen_at'])

        chat1 = self.store.chat('101@s.whatsapp.net')
        self.assertEqual(chat1['unread_count'], 1)

        # 2. Outgoing message is marked seen immediately
        msg2 = Message('m2', '101@s.whatsapp.net', 'owner@s.whatsapp.net', 'I reply now', 1010.0, 'outgoing')
        self.store.ingest(msg2)
        row2 = self.store.rows('SELECT * FROM wa_messages WHERE message_id=?', ('m2',))[0]
        self.assertEqual(row2['seen_at'], 1010.0)

        # Chat unread count should now be 0, and m1 should also be marked seen via reply
        chat1_after = self.store.chat('101@s.whatsapp.net')
        self.assertEqual(chat1_after['unread_count'], 0)
        self.assertEqual(chat1_after['read_through'], 1010.0)
        row1_after = self.store.rows('SELECT * FROM wa_messages WHERE message_id=?', ('m1',))[0]
        self.assertIsNotNone(row1_after['seen_at'])

    def test_phone_count_preserves_tied_unread_and_unknown_receipts(self):
        chat = "202@s.whatsapp.net"
        for i in range(4):
            self.store.ingest(Message(f"tie{i}", chat, chat, "Hi", 1000.0))
        self.store.sync_read_state({"chatId": chat, "messageId": "missing", "timestamp": 1100.0})
        self.assertEqual(self.store.chat(chat)["unread_count"], 4)
        self.store.sync_read_state({"chatId": chat, "unreadCount": 2})
        self.assertEqual(self.store.chat(chat)["unread_count"], 2)

    def test_read_receipt_from_phone_marks_message_seen(self):
        # Incoming message
        msg = Message('m10', '102@s.whatsapp.net', '102@s.whatsapp.net', 'Please check this', 2000.0, 'incoming')
        self.store.ingest(msg)
        chat = self.store.chat('102@s.whatsapp.net')
        self.assertEqual(chat['unread_count'], 1)

        # Simulating user opening WhatsApp on phone and reading message (message.read_state event)
        self.store.sync_read_state({
            'event': 'message.read_state',
            'chatId': '102@s.whatsapp.net',
            'messageId': 'm10',
            'status': 'read',
            'timestamp': 2005.0
        })

        row = self.store.rows('SELECT * FROM wa_messages WHERE message_id=?', ('m10',))[0]
        self.assertEqual(row['seen_at'], 2005.0)

        chat_after = self.store.chat('102@s.whatsapp.net')
        self.assertEqual(chat_after['unread_count'], 0)
        self.assertGreaterEqual(chat_after['read_through'], 2000.0)

    def test_chat_read_state_marks_all_prior_messages_seen(self):
        # Two incoming messages in chat
        self.store.ingest(Message('m20', '103@s.whatsapp.net', '103@s.whatsapp.net', 'First message', 3000.0, 'incoming'))
        self.store.ingest(Message('m21', '103@s.whatsapp.net', '103@s.whatsapp.net', 'Second message', 3010.0, 'incoming'))

        chat = self.store.chat('103@s.whatsapp.net')
        self.assertEqual(chat['unread_count'], 2)

        # Phone marks chat read (unreadCount: 0)
        self.store.sync_read_state({
            'event': 'chat.read_state',
            'chatId': '103@s.whatsapp.net',
            'unreadCount': 0,
            'timestamp': 3020.0
        })

        chat_after = self.store.chat('103@s.whatsapp.net')
        self.assertEqual(chat_after['unread_count'], 0)

        rows = self.store.rows('SELECT seen_at FROM wa_messages WHERE chat_id=? ORDER BY timestamp ASC', ('103@s.whatsapp.net',))
        self.assertIsNotNone(rows[0]['seen_at'])
        self.assertIsNotNone(rows[1]['seen_at'])

    def test_distinguish_seen_vs_unseen_in_unread_query(self):
        # Chat A: completely unseen message
        self.store.ingest(Message('mA', 'chatA@s.whatsapp.net', 'chatA@s.whatsapp.net', 'Unseen from Alice', 4000.0, 'incoming'))
        self.store.identify_contact('chatA@s.whatsapp.net', 'Alice')

        # Chat B: seen message on phone, but NOT replied to
        self.store.ingest(Message('mB', 'chatB@s.whatsapp.net', 'chatB@s.whatsapp.net', 'Seen from Bob', 4010.0, 'incoming'))
        self.store.identify_contact('chatB@s.whatsapp.net', 'Bob')
        self.store.sync_read_state({
            'event': 'message.read_state',
            'chatId': 'chatB@s.whatsapp.net',
            'messageId': 'mB',
            'timestamp': 4015.0
        })

        # Query unread messages
        res = self.service.query('unread')
        self.assertIn(res.status, {'success', 'partial'})

        # records should only contain Chat A (unseen)
        records = res.data['records']
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['chat_id'], 'chatA@s.whatsapp.net')
        self.assertEqual(records[0]['seen_status'], 'unseen')
        self.assertFalse(records[0]['is_seen'])

        # seen_unreplied_records should contain Chat B (seen manually by user, but unreplied)
        seen_unreplied = res.data.get('seen_unreplied_records', [])
        self.assertEqual(len(seen_unreplied), 1)
        self.assertEqual(seen_unreplied[0]['chat_id'], 'chatB@s.whatsapp.net')
        self.assertEqual(seen_unreplied[0]['seen_status'], 'seen')
        self.assertTrue(seen_unreplied[0]['is_seen'])

        # ToolResult summary text must clearly distinguish seen vs unseen
        self.assertIn('truly unseen', res.summary)
        self.assertIn('seen manually awaiting reply', res.summary)

    def test_unreplied_action_distinguishes_seen_and_unseen(self):
        self.store.ingest(Message('mX', 'chatX@s.whatsapp.net', 'chatX@s.whatsapp.net', 'Message X', 5000.0, 'incoming'))
        self.store.ingest(Message('mY', 'chatY@s.whatsapp.net', 'chatY@s.whatsapp.net', 'Message Y', 5010.0, 'incoming'))
        self.store.sync_read_state({
            'event': 'message.read_state',
            'chatId': 'chatX@s.whatsapp.net',
            'messageId': 'mX',
            'timestamp': 5012.0
        })

        res = self.service.query('unreplied')
        records = res.data['records']
        self.assertEqual(len(records), 2)
        by_chat = {r['chat_id']: r for r in records}
        self.assertEqual(by_chat['chatX@s.whatsapp.net']['seen_status'], 'seen')
        self.assertEqual(by_chat['chatY@s.whatsapp.net']['seen_status'], 'unseen')

    def test_seen_action(self):
        self.store.ingest(Message('mS1', 'chatS@s.whatsapp.net', 'chatS@s.whatsapp.net', 'Seen msg', 6000.0, 'incoming'))
        self.store.sync_read_state({
            'event': 'message.read_state',
            'chatId': 'chatS@s.whatsapp.net',
            'messageId': 'mS1',
            'timestamp': 6005.0
        })

        res = self.service.query('seen')
        self.assertEqual(len(res.data['records']), 1)
        self.assertEqual(res.data['records'][0]['chat_id'], 'chatS@s.whatsapp.net')
        self.assertEqual(res.data['records'][0]['seen_status'], 'seen')

    def test_conversation_includes_per_message_seen_flag(self):
        self.store.ingest(Message('msg1', 'chatC@s.whatsapp.net', 'chatC@s.whatsapp.net', 'Hi', 7000.0, 'incoming'))
        self.store.ingest(Message('msg2', 'chatC@s.whatsapp.net', 'chatC@s.whatsapp.net', 'Are you free?', 7005.0, 'incoming'))
        # Mark msg1 read, but msg2 remains unread
        self.store.sync_read_state({
            'event': 'message.read_state',
            'chatId': 'chatC@s.whatsapp.net',
            'messageId': 'msg1',
            'timestamp': 7002.0
        })

        convo = self.store.conversation('chatC@s.whatsapp.net')
        by_id = {m['message_id']: m for m in convo}
        self.assertTrue(by_id['msg1']['seen'])
        self.assertEqual(by_id['msg1']['seen_status'], 'seen')
        self.assertFalse(by_id['msg2']['seen'])
        self.assertEqual(by_id['msg2']['seen_status'], 'unseen')

    def test_proactive_manager_ignores_manually_seen_messages(self):
        pm = ProactiveManager(self.store, clock=lambda: 8010.0)
        self.store.ingest(Message('mP1', 'chatP@s.whatsapp.net', 'chatP@s.whatsapp.net', 'Hello owner', 8000.0, 'incoming'))
        self.store.identify_contact('chatP@s.whatsapp.net', 'Partner')

        # When unseen, proactive manager finds it
        notice = pm.next()
        self.assertIsNotNone(notice)
        self.assertEqual(notice['kind'], 'inbox')
        self.assertEqual(notice['ids'], ['mP1'])

        # Reset notified_at to simulate arrival before read
        self.store.db.execute('UPDATE wa_messages SET notified_at=NULL WHERE message_id=?', ('mP1',))

        # Now mark as seen manually on phone
        self.store.sync_read_state({
            'event': 'message.read_state',
            'chatId': 'chatP@s.whatsapp.net',
            'messageId': 'mP1',
            'timestamp': 8005.0
        })

        # Proactive manager should now ignore it completely because it's already seen
        notice_after = pm.next()
        self.assertIsNone(notice_after)

    def test_proactive_manager_skips_stale_and_replied_relays(self):
        now = 1_797_040_000.0
        pm = ProactiveManager(self.store, clock=lambda: now)
        chat_id = 'chatR@s.whatsapp.net'

        # 1. Stale urgent alert (2 days old) must be suppressed, not spoken on restart
        m_old = Message('mOld', chat_id, chat_id, 'Urgent call me', now - 2 * 86400, 'incoming')
        self.store.ingest(m_old)
        self.store.identify_contact(chat_id, 'Old Contact')
        self.store.alert(m_old, 95, 'urgent', 'Urgent', notify_owner=True)
        self.assertIsNone(pm.next_relay())

        # 2. Fresh urgent alert where owner already replied manually must be suppressed
        chat_replied = 'chatRep@s.whatsapp.net'
        m_rep = Message('mRep1', chat_replied, chat_replied, 'Urgent help', now - 120, 'incoming')
        self.store.ingest(m_rep)
        self.store.identify_contact(chat_replied, 'Replied Contact')
        self.store.alert(m_rep, 95, 'urgent', 'Urgent', notify_owner=True)
        self.store.ingest(Message('mRep2', chat_replied, chat_replied, 'On it!', now - 60, 'outgoing'))
        self.assertIsNone(pm.next_relay())

        # 3. Fresh unhandled urgent alert MUST fire with age label
        chat_fresh = 'chatFresh@s.whatsapp.net'
        m_fresh = Message('mFresh', chat_fresh, chat_fresh, 'Call me asap please', now - 300, 'incoming')
        self.store.ingest(m_fresh)
        self.store.identify_contact(chat_fresh, 'Fresh Contact')
        self.store.alert(m_fresh, 95, 'urgent', 'Urgent', notify_owner=True)
        relay = pm.next_relay()
        self.assertIsNotNone(relay)
        self.assertEqual(relay['platform'], 'whatsapp')
        self.assertIn('5m ago', relay['announcement'])

    def test_whatsapp_tool_actions_dispatch(self):
        from core.execution_policy import set_trust, TRUST_LOCAL_OWNER
        from actions.whatsapp import whatsapp
        set_trust(TRUST_LOCAL_OWNER)

        for act in ['unseen', 'seen', 'unreplied']:
            res = whatsapp({'action': act})
            self.assertIn(res.status, {'success', 'partial'})
            self.assertIn('records', res.data)

if __name__ == '__main__':
    unittest.main()

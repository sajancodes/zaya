import unittest
import time
from services.whatsapp.store import WhatsAppStore
from services.whatsapp.service import WhatsAppService
from services.whatsapp.models import Message
from services.whatsapp.chat_simulation import ChatSimulator, infer_kinship_from_text
import services.whatsapp.service as service_module
from actions.whatsapp import whatsapp
from core.execution_policy import set_trust, TRUST_LOCAL_OWNER

class WhatsAppChatSimulationTests(unittest.TestCase):
    def setUp(self):
        self.store = WhatsAppStore(':memory:')
        self.service = WhatsAppService(self.store)
        self.simulator = self.service.simulator
        self._orig_service = service_module._service
        service_module._service = self.service
        set_trust(TRUST_LOCAL_OWNER)

    def tearDown(self):
        service_module._service = self._orig_service
        self.store.db.close()

    def test_infer_kinship_from_text(self):
        res1 = infer_kinship_from_text('Arpana Didi')
        self.assertIsNotNone(res1)
        self.assertEqual(res1['kinship'], 'didi')
        self.assertEqual(res1['relationship'], 'elder sister')

        res2 = infer_kinship_from_text('Sushil Dada')
        self.assertIsNotNone(res2)
        self.assertEqual(res2['kinship'], 'dada')

        res3 = infer_kinship_from_text('John Smith')
        self.assertIsNone(res3)

    def test_resolve_chat_by_kinship(self):
        # Seed Arpana with kinship 'didi'
        didi_jid = '61410772056@s.whatsapp.net'
        self.store.db.execute("INSERT INTO wa_chats (chat_id, title, last_message_at, unread_count) VALUES (?, 'Arpana✨', 1000.0, 0)", (didi_jid,))
        self.simulator.update_contact_profile(
            didi_jid,
            kinship='didi',
            relationship='elder sister',
            emotional_tone='warm, familial, loving sibling kinship',
            aliases=['didi', 'arpana didi', 'arpana']
        )

        # resolve_chat with "didi" must resolve to Arpana
        resolved = self.service.resolve_chat('didi')
        self.assertEqual(resolved, didi_jid)

        resolved_full = self.service.resolve_chat('Arpana Didi')
        self.assertEqual(resolved_full, didi_jid)

    def test_chat_simulation_timeline_and_screen(self):
        didi_jid = '61410772056@s.whatsapp.net'
        self.store.db.execute("INSERT INTO wa_chats (chat_id, title, last_message_at, unread_count) VALUES (?, 'Arpana✨', 1050.0, 1)", (didi_jid,))
        self.simulator.update_contact_profile(
            didi_jid,
            kinship='didi',
            relationship='elder sister',
            emotional_tone='warm, familial',
            notes='Sajan elder sister'
        )

        # Ingest history
        self.store.ingest(Message('m1', didi_jid, didi_jid, 'Malami jane hola ni', 1000.0, 'incoming'))
        self.store.ingest(Message('m2', didi_jid, 'owner@s.whatsapp.net', 'Ma ta jannaaa', 1010.0, 'outgoing'))
        self.store.ingest(Message('m3', didi_jid, didi_jid, 'Laune ki nalaune', 1020.0, 'incoming'))

        # Simulate without mark_as_seen
        sim = self.simulator.simulate(didi_jid, limit=10, mark_as_seen=False)
        self.assertEqual(sim['contact']['kinship'], 'didi')
        self.assertEqual(sim['contact']['relationship'], 'elder sister')
        self.assertEqual(len(sim['messages']), 3)
        self.assertTrue(sim['state']['awaiting_owner_reply'])
        self.assertEqual(sim['state']['who_spoke_last'], 'contact')

        # Screen rendering checks
        screen = sim['screen_simulation']
        self.assertIn('CHAT SIMULATION:', screen)
        self.assertIn('Arpana', screen)
        self.assertIn('elder sister', screen)
        self.assertIn('Malami jane hola ni', screen)
        self.assertIn('Ma ta jannaaa', screen)
        self.assertIn('Laune ki nalaune', screen)

        # Now simulate with mark_as_seen=True
        sim_seen = self.simulator.simulate(didi_jid, limit=10, mark_as_seen=True)
        self.assertTrue(sim_seen['state']['seen_by_owner'])
        self.assertEqual(sim_seen['state']['unseen_count'], 0)

        # Database must reflect 0 unread
        chat = self.store.chat(didi_jid)
        self.assertEqual(chat['unread_count'], 0)

    def test_mark_all_seen_clears_historical_backlog(self):
        # Seed two chats with unseen messages
        self.store.ingest(Message('msgA', 'chat1@s.whatsapp.net', 'chat1@s.whatsapp.net', 'Old 1', 100.0, 'incoming'))
        self.store.ingest(Message('msgB', 'chat2@s.whatsapp.net', 'chat2@s.whatsapp.net', 'Old 2', 200.0, 'incoming'))

        self.assertEqual(self.store.chat('chat1@s.whatsapp.net')['unread_count'], 1)
        self.assertEqual(self.store.chat('chat2@s.whatsapp.net')['unread_count'], 1)

        res = self.simulator.mark_all_seen(through=300.0)
        self.assertEqual(res['status'], 'success')
        self.assertEqual(res['updated_chats'], 2)

        self.assertEqual(self.store.chat('chat1@s.whatsapp.net')['unread_count'], 0)
        self.assertEqual(self.store.chat('chat2@s.whatsapp.net')['unread_count'], 0)

    def test_tool_simulate_chat_action(self):
        didi_jid = '61410772056@s.whatsapp.net'
        self.store.db.execute("INSERT INTO wa_chats (chat_id, title, last_message_at, unread_count) VALUES (?, 'Arpana✨', 500.0, 0)", (didi_jid,))
        self.simulator.update_contact_profile(didi_jid, kinship='didi')
        self.store.ingest(Message('m1', didi_jid, didi_jid, 'Hello brother', 500.0, 'incoming'))

        res = whatsapp({'action': 'simulate_chat', 'chat': 'didi'})
        self.assertIn(res.status, {'success', 'partial'})
        self.assertIn('CHAT SIMULATION', res.summary)
        self.assertEqual(res.data['contact']['kinship'], 'didi')

    def test_tool_mark_seen_action(self):
        self.store.ingest(Message('mX', 'chatX@s.whatsapp.net', 'chatX@s.whatsapp.net', 'Saw this', 1000.0, 'incoming'))
        res = whatsapp({'action': 'mark_seen', 'chat': 'chatX@s.whatsapp.net'})
        self.assertEqual(res.status, 'success')
        self.assertEqual(self.store.chat('chatX@s.whatsapp.net')['unread_count'], 0)

        # Mark all seen
        res_all = whatsapp({'action': 'mark_seen'})
        self.assertEqual(res_all.status, 'success')
        self.assertIn('marked as seen', res_all.summary)

    def test_saved_name_nickname_resolution_and_sync(self):
        mote_jid = '9779764488044@s.whatsapp.net'
        # Ingest incoming message with pushname 'Sumiran'
        self.store.ingest(Message('m_sum', mote_jid, mote_jid, 'Bro meet at 5', 1000.0, 'incoming', display_name='Sumiran'))

        # Sync phone address-book contact with saved_name='mote'
        self.store.sync_contacts([{'id': mote_jid, 'name': 'mote', 'notify': 'Sumiran'}])

        # Chat title and contact display should reflect saved_name
        chat = self.store.chat(mote_jid)
        self.assertEqual(chat['title'], 'mote')

        # Both 'mote' and 'sumiran' must resolve
        self.assertEqual(self.service.resolve_chat('mote'), mote_jid)
        self.assertEqual(self.service.resolve_chat('sumiran'), mote_jid)

        # Searching for 'mote' must match
        search_res = self.service.query('search', query='mote')
        self.assertIn(search_res.status, {'success', 'partial'})
        self.assertTrue(len(search_res.data['records']) >= 1)

        # Simulation must display both saved_name and pushname
        sim = self.simulator.simulate('mote', limit=5, mark_as_seen=False)
        self.assertIn('mote (Sumiran)', sim['screen_simulation'])

    def test_multiple_didis_disambiguation(self):
        binita_jid = '9779704033178@s.whatsapp.net'
        arpana_jid = '61410772056@s.whatsapp.net'

        self.store.ingest(Message('m_b', binita_jid, binita_jid, 'Ma timro didi', 2000.0, 'incoming', display_name='😉'))
        self.store.ingest(Message('m_a', arpana_jid, arpana_jid, 'Bhai k xa', 1000.0, 'incoming', display_name='Arpana✨'))

        self.simulator.update_contact_profile(binita_jid, kinship='didi', relationship='elder sister', aliases=['binita didi', 'binita'])
        self.simulator.update_contact_profile(arpana_jid, kinship='didi', relationship='elder sister', aliases=['arpana didi', 'arpana'])

        # Specific names resolve to specific Didis
        self.assertEqual(self.service.resolve_chat('Binita Didi'), binita_jid)
        self.assertEqual(self.service.resolve_chat('Arpana Didi'), arpana_jid)

        # Generic 'didi' resolves to the most recently active one (Binita with ts=2000)
        self.assertEqual(self.service.resolve_chat('didi'), binita_jid)

    def test_simulate_all_chats(self):
        chat1 = 'c1@s.whatsapp.net'
        chat2 = 'c2@s.whatsapp.net'
        self.store.ingest(Message('m_c1', chat1, chat1, 'Hello from chat 1', 100.0, 'incoming', display_name='Alice'))
        self.store.ingest(Message('m_c2', chat2, chat2, 'Hello from chat 2', 200.0, 'incoming', display_name='Bob'))

        res = self.simulator.simulate_all(limit_per_chat=10)
        self.assertEqual(res['total_chats'], 2)
        self.assertEqual(res['total_messages'], 2)
        self.assertIn('Alice', res['combined_simulation'])
        self.assertIn('Bob', res['combined_simulation'])

        # Test tool action
        tool_res = whatsapp({'action': 'simulate_all'})
        self.assertEqual(tool_res.status, 'success')
        self.assertIn('Alice', tool_res.summary)
        self.assertIn('Bob', tool_res.summary)

    def test_fast_greeting_reflex(self):
        from services.whatsapp.handler import fast_greeting_reflex

        # Greetings match
        r1 = fast_greeting_reflex('Hi!')
        self.assertIsNotNone(r1)
        self.assertTrue(r1['should_reply'])
        self.assertFalse(r1['needs_owner'])
        self.assertIn('AI assistant', r1['reply'])

        # Kinship customization
        r_didi = fast_greeting_reflex('Namaste', {'kinship': 'didi'})
        self.assertIsNotNone(r_didi)
        self.assertIn('Namaste Didi', r_didi['reply'])

        r_dada = fast_greeting_reflex('Oi', {'kinship': 'dada'})
        self.assertIsNotNone(r_dada)
        self.assertIn('Namaste Dada', r_dada['reply'])

        # Non-greeting does not match
        r_none = fast_greeting_reflex('Can you send me the invoice and pay 50 dollars?')
        self.assertIsNone(r_none)

    def test_auto_reply_millisecond_prioritization_for_new_chat(self):
        from services.whatsapp.handler import ReplyWorker
        from unittest.mock import MagicMock
        from core.tool_result import ToolResult

        adapter = MagicMock()
        adapter.send.return_value = ToolResult('success', 'Sent', {'message_id': 'out_1'})

        classifier = MagicMock()
        generator = MagicMock()

        worker = ReplyWorker(self.store, adapter, classifier=classifier, generator=generator)

        # 1. New chat in auto mode has 0.0s quiet delay (prioritized immediately)
        new_chat_id = '9779800000000@s.whatsapp.net'
        self.store.ingest(Message('m_new_1', new_chat_id, new_chat_id, 'Hello!', 500.0, 'incoming', 'native_bridge', display_name='New Contact'))
        self.store.set_mode(new_chat_id, 'auto')

        delay = worker._effective_quiet_delay(new_chat_id)
        self.assertEqual(delay, 0.0)

        # Process greeting in new chat
        t0 = time.monotonic()
        msg = Message('m_new_1', new_chat_id, new_chat_id, 'Hello!', 500.0, 'incoming', 'native_bridge', display_name='New Contact')
        worker._process([msg])
        elapsed = time.monotonic() - t0

        # Should be processed in milliseconds without calling classifier or generator
        self.assertLess(elapsed, 0.5)
        classifier.assert_not_called()
        generator.assert_not_called()
        adapter.send.assert_called_once()
        call_args = adapter.send.call_args[0]
        self.assertEqual(call_args[0], new_chat_id)
        self.assertIn('Zaya · Sajan Rai’s AI assistant:', call_args[1])
        self.assertIn('Hello!', call_args[1])

        # 2. Existing chat in auto mode has 0.1s debounce
        self.store.ingest(Message('out_ai_1', new_chat_id, 'zaya', 'Hello back', 501.0, 'outgoing', ai_generated=True))
        delay_existing = worker._effective_quiet_delay(new_chat_id)
        self.assertEqual(delay_existing, 0.1)

        worker.close()

if __name__ == '__main__':
    unittest.main()

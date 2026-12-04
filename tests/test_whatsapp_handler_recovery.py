import unittest
import time
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock
from services.whatsapp.models import Message
from services.whatsapp.handler import ReplyWorker

class ReplyWorkerDrainRecoveryTests(unittest.TestCase):
    def test_transient_sqlite_error_and_drain_cleanup(self):
        # Mock store with transient sqlite operational error on rows
        store = MagicMock()
        store.canonical_chat.side_effect = lambda cid: cid

        call_count = 0
        def flaky_rows(query, params=()):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise sqlite3.OperationalError('database is locked')
            return []

        store.rows.side_effect = flaky_rows
        adapter = MagicMock()

        worker = ReplyWorker(store, adapter, quiet_seconds=0.05)
        msg = Message('m_retry', 'chat_retry@s.whatsapp.net', 'sender', 'Hello', 100.0)

        # Enqueue should start drain
        worker.enqueue(msg)

        # Wait for worker drain to finish
        time.sleep(0.5)

        # Drain must clean up pending and release slot
        self.assertNotIn('chat_retry@s.whatsapp.net', worker._pending)
        self.assertEqual(worker.slots._value, 50)
        worker.close()

    def test_reenqueue_during_drain_exit_keeps_the_new_worker(self):
        store = MagicMock()
        store.canonical_chat.side_effect = lambda chat_id: chat_id
        chat = 'chat_retry@s.whatsapp.net'
        worker = ReplyWorker(store, MagicMock(), quiet_seconds=0)
        worker.pool.shutdown()
        worker.pool = ThreadPoolExecutor(max_workers=1)
        processed = []
        done = threading.Event()

        def process(messages):
            processed.extend(message.message_id for message in messages)
            if 'second' in processed:
                done.set()
            return True

        notify = worker._condition.notify_all

        def enqueue_during_exit():
            if processed == ['first'] and chat not in worker._pending:
                worker.enqueue(Message('second', chat, 'sender', 'Second', 101.0))
            notify()

        worker._process_messages = process
        worker._condition.notify_all = enqueue_during_exit
        try:
            worker.enqueue(Message('first', chat, 'sender', 'First', 100.0))
            self.assertTrue(done.wait(2))
            self.assertEqual(processed, ['first', 'second'])
        finally:
            worker.close()

if __name__ == '__main__':
    unittest.main()

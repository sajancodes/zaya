"""Hermes send intents: stale pending expires and resends; fresh/non-pending never do."""
import time
from unittest.mock import MagicMock

import pytest

from services.whatsapp.store import WhatsAppStore
from services.whatsapp.hermes_adapter import HermesAdapter

CHAT = "9841000000@s.whatsapp.net"


def _adapter_with_intent(rid, age_s, status="pending", text="hello"):
    store = WhatsAppStore(":memory:")
    transport = MagicMock()
    proc = MagicMock(returncode=0)
    proc.stdout = '{"success": true, "message_id": "m1", "messageId": "m1"}'
    transport.send.return_value = proc
    transport.send_media.return_value = proc
    adapter = HermesAdapter(store, transport=transport)
    assert store.reserve_send(rid, CHAT, text)
    with store.lock, store.db:
        store.db.execute(
            "UPDATE wa_send_intents SET status=?, created_at=? WHERE request_id=?",
            (status, time.time() - age_s, rid))
    return store, transport, adapter


def test_stale_pending_expires_and_message_resends():
    store, transport, adapter = _adapter_with_intent("r-stale", 160)
    res = adapter.send(CHAT, "hello", "r-stale")
    assert res.status == "success"
    assert transport.send.call_count == 1
    row = store.rows("SELECT status, message_id FROM wa_send_intents WHERE request_id='r-stale'")[0]
    assert row["status"] == "accepted" and row["message_id"] == "m1"


def test_fresh_pending_is_not_expired_or_resent():
    store, transport, adapter = _adapter_with_intent("r-fresh", 140)
    res = adapter.send(CHAT, "hello", "r-fresh")
    assert res.status == "partial"
    assert transport.send.call_count == 0
    assert store.rows("SELECT status FROM wa_send_intents WHERE request_id='r-fresh'")[0]["status"] == "pending"


@pytest.mark.parametrize("status,expected", [("accepted", "success"), ("failed", "partial")])
def test_non_pending_intents_never_expire(status, expected):
    store, transport, adapter = _adapter_with_intent(f"r-{status}", 600, status=status)
    res = adapter.send(CHAT, "hello", f"r-{status}")
    assert res.status == expected
    assert res.data.get("deduplicated") is True
    assert transport.send.call_count == 0


def test_expiry_only_touches_the_requested_id():
    store, transport, adapter = _adapter_with_intent("r-mine", 600)
    assert store.reserve_send("r-other", CHAT, "hello")
    with store.lock, store.db:
        store.db.execute("UPDATE wa_send_intents SET created_at=? WHERE request_id='r-other'", (time.time() - 600,))
    res = adapter.send(CHAT, "hello", "r-mine")
    assert res.status == "success"
    assert store.rows("SELECT status FROM wa_send_intents WHERE request_id='r-other'")[0]["status"] == "pending"

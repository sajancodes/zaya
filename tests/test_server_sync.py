import json
from unittest.mock import MagicMock, patch
import pytest

from core.server_sync import ServerSyncClient, ServerSyncWorker
from services.whatsapp.models import Message
from services.whatsapp.store import WhatsAppStore


def test_server_sync_client_heartbeat():
    client = ServerSyncClient("http://127.0.0.1:3456", "test-token")
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps({"success": True, "ownerOnline": True}).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp

    with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
        success = client.send_heartbeat(status="online", current_activity=[{"summary": "Coding"}])
        assert success is True
        assert mock_urlopen.called
        req = mock_urlopen.call_args[0][0]
        assert req.get_header("Authorization") == "Bearer test-token"
        assert req.get_method() == "POST"
        body = json.loads(req.data.decode("utf-8"))
        assert body["deviceId"] == "desktop_main"
        assert body["status"] == "online"
        assert body["activity"][0]["summary"] == "Coding"


def test_server_sync_worker_ingestion():
    store = WhatsAppStore(":memory:")
    cfg = {
        "enabled": True,
        "url": "http://127.0.0.1:3456",
        "token": "secret-token",
        "heartbeat_interval": 10,
    }
    worker = ServerSyncWorker(store=store, config=cfg)

    mock_sync_data = {
        "success": True,
        "messages": [
            {
                "message_id": "server_msg_101",
                "chat_id": "9779811111111@s.whatsapp.net",
                "sender_id": "9779811111111@s.whatsapp.net",
                "text": "Hello Sajan, this is an offline test message",
                "timestamp": 1700000000.0,
                "direction": "incoming",
                "ai_generated": 0,
            },
            {
                "message_id": "server_msg_102",
                "chat_id": "9779811111111@s.whatsapp.net",
                "sender_id": "me",
                "text": "Hello! Zaya here, Sajan's AI assistant. Sajan is currently offline...",
                "timestamp": 1700000002.0,
                "direction": "outgoing",
                "ai_generated": 1,
            },
        ],
        "alerts": [
            {
                "alert_id": "alert_201",
                "message_id": "server_msg_101",
                "score": 75,
                "chat_id": "9779811111111@s.whatsapp.net",
                "reason": "Contact asked for urgent collaboration",
            }
        ],
    }

    with patch.object(worker.client, "fetch_offline_messages", return_value=mock_sync_data), \
         patch.object(worker.client, "acknowledge_sync", return_value=True) as mock_ack:

        synced_count = worker.sync_offline_messages()
        assert synced_count == 2
        from core.proactive_manager import ProactiveManager
        assert ProactiveManager(store).next() is None
        assert len(store.rows("SELECT alert_id FROM wa_alerts")) == 1
        mock_ack.assert_called_once_with(["server_msg_101", "server_msg_102"], ["alert_201"])

        # Verify ingested in WhatsAppStore (store.conversation returns newest first)
        chat_msgs = store.conversation("9779811111111@s.whatsapp.net")
        assert len(chat_msgs) == 2
        texts = [m["text"] for m in chat_msgs]
        assert "Hello Sajan, this is an offline test message" in texts
        assert "Hello! Zaya here, Sajan's AI assistant. Sajan is currently offline..." in texts



def test_sync_routes_instagram_and_defers_unmatched_whatsapp_alert():
    from services.instagram.store import InstagramStore

    whatsapp = WhatsAppStore(":memory:")
    instagram = InstagramStore(":memory:")
    worker = ServerSyncWorker(
        store=whatsapp, instagram_store=instagram,
        config={"url": "http://127.0.0.1:3456", "token": "test-token"},
    )
    data = {
        "messages": [{"message_id": "ig-provider-id", "chat_id": "ig_123", "text": "Hi"}],
        "alerts": [{"alert_id": "wa-pending", "chat_id": "contact@s.whatsapp.net", "message_id": "not-yet-imported"}],
    }
    with patch.object(worker.client, "fetch_offline_messages", return_value=data), \
         patch.object(worker.client, "acknowledge_sync", return_value=True) as ack:
        assert worker.sync_offline_messages() == 1
        ack.assert_called_once_with(["ig-provider-id"], [])
    assert instagram.get_conversation("123")[0]["handled"]
    assert not whatsapp.rows("SELECT message_id FROM wa_messages")

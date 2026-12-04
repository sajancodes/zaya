"""Unit tests for Zaya's Instagram Business integration.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from unittest.mock import MagicMock, patch
import urllib.request
import urllib.error

import pytest

from core.tool_result import ToolResult
from services.instagram.client import InstagramClient
from services.instagram.handler import InstagramReplyWorker
from services.instagram.models import InstagramConfig, InstagramMessage
from services.instagram.policy import generate_reply
from services.instagram.service import InstagramService
from services.instagram.store import InstagramStore
from services.instagram.webhook import InstagramWebhookServer
from actions.instagram import instagram


@pytest.fixture
def mem_store():
    store = InstagramStore(":memory:")
    yield store
    store.close()


@pytest.fixture
def dummy_config():
    return InstagramConfig(
        page_access_token="test_page_token_123",
        instagram_account_id="17841400000000000",
        page_id="100000000000000",
        app_secret="test_app_secret_xyz",
        verify_token="test_verify_token",
        webhook_port=18085,
        webhook_path="/webhook/instagram",
        auto_reply=True,
        quiet_seconds=0.1,
    )


class TestInstagramStore:
    def test_save_and_deduplicate(self, mem_store):
        msg = InstagramMessage(
            message_id="mid_001",
            chat_id="user_123",
            sender_id="user_123",
            recipient_id="page_456",
            text="Hello Zaya!",
            timestamp=time.time(),
            direction="incoming",
        )
        # First insertion should succeed
        assert mem_store.save_message(msg) is True

        # Second insertion with same ID should be ignored (deduplicated)
        assert mem_store.save_message(msg) is False

        # Chat unread count should be 1
        chat = mem_store.get_chat("user_123")
        assert chat is not None
        assert chat["unread_count"] == 1
        assert chat["mode"] == "auto"

        # Reading marks chat read
        mem_store.mark_chat_read("user_123")
        chat = mem_store.get_chat("user_123")
        assert chat["unread_count"] == 0

    def test_conversation_retrieval(self, mem_store):
        for i in range(5):
            msg = InstagramMessage(
                message_id=f"mid_{i}",
                chat_id="user_abc",
                sender_id="user_abc" if i % 2 == 0 else "me",
                recipient_id="page_456" if i % 2 == 0 else "user_abc",
                text=f"Message {i}",
                timestamp=time.time() + i,
                direction="incoming" if i % 2 == 0 else "outgoing",
            )
            mem_store.save_message(msg)

        history = mem_store.get_conversation("user_abc", limit=10)
        assert len(history) == 5
        assert history[0]["text"] == "Message 0"
        assert history[-1]["text"] == "Message 4"

    def test_chat_modes(self, mem_store):
        mem_store.set_chat_mode("user_mode_test", "manual")
        chat = mem_store.get_chat("user_mode_test")
        assert chat["mode"] == "manual"

        mem_store.set_chat_mode("user_mode_test", "paused")
        chat = mem_store.get_chat("user_mode_test")
        assert chat["mode"] == "paused"

        with pytest.raises(ValueError):
            mem_store.set_chat_mode("user_mode_test", "invalid_mode")


class TestInstagramClient:
    def test_send_message_success(self, dummy_config):
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"recipient_id": "user_123", "message_id": "m_sent_1"}
        mock_session.post.return_value = mock_resp

        client = InstagramClient(dummy_config, session=mock_session)
        res = client.send_message("user_123", "Hello from Zaya")

        assert res["success"] is True
        assert res["message_id"] == "m_sent_1"
        mock_session.post.assert_called_once()
        args, kwargs = mock_session.post.call_args
        assert kwargs["json"]["recipient"]["id"] == "user_123"
        assert kwargs["json"]["message"]["text"] == "Hello from Zaya"

    def test_send_message_error(self, dummy_config):
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = False
        mock_resp.status_code = 400
        mock_resp.json.return_value = {
            "error": {"message": "Invalid token", "code": 190}
        }
        mock_session.post.return_value = mock_resp

        client = InstagramClient(dummy_config, session=mock_session)
        res = client.send_message("user_123", "Hello")

        assert res["success"] is False
        assert "Invalid token" in res["error"]
        assert res["code"] == 190

    def test_send_action(self, dummy_config):
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"success": True}
        mock_session.post.return_value = mock_resp

        client = InstagramClient(dummy_config, session=mock_session)
        res = client.send_action("user_123", "typing_on")

        assert res["success"] is True
        args, kwargs = mock_session.post.call_args
        assert kwargs["json"]["sender_action"] == "typing_on"


class TestInstagramWebhook:
    @staticmethod
    def _open_local(req):
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req)

    def test_get_challenge_verification(self, dummy_config):
        callback = MagicMock()
        server = InstagramWebhookServer(dummy_config, message_callback=callback, host="127.0.0.1")
        server.start()
        time.sleep(0.1)

        try:
            # 1. Valid verification handshake
            url = f"http://127.0.0.1:{dummy_config.webhook_port}/webhook/instagram?hub.mode=subscribe&hub.verify_token=test_verify_token&hub.challenge=challenge_12345"
            with self._open_local(url) as resp:
                assert resp.status == 200
                assert resp.read().decode("utf-8") == "challenge_12345"

            # 2. Invalid verify_token handshake
            bad_url = f"http://127.0.0.1:{dummy_config.webhook_port}/webhook/instagram?hub.mode=subscribe&hub.verify_token=wrong_token&hub.challenge=challenge_12345"
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                self._open_local(bad_url)
            assert exc_info.value.code == 403

        finally:
            server.close()

    def test_post_event_signature_verification(self, dummy_config):
        received_messages = []
        server = InstagramWebhookServer(
            dummy_config,
            message_callback=lambda msg: received_messages.append(msg),
            host="127.0.0.1",
        )
        server.start()
        time.sleep(0.1)

        try:
            payload = {
                "object": "instagram",
                "entry": [
                    {
                        "id": "100000000000000",
                        "time": 1731679000,
                        "messaging": [
                            {
                                "sender": {"id": "user_789"},
                                "recipient": {"id": "page_456"},
                                "timestamp": 1731679000000,
                                "message": {
                                    "mid": "mid_test_webhook_01",
                                    "text": "Hey Zaya, can you help me?",
                                },
                            }
                        ],
                    }
                ],
            }
            body = json.dumps(payload).encode("utf-8")
            valid_sig = "sha256=" + hmac.new(
                dummy_config.app_secret.encode("utf-8"), body, hashlib.sha256
            ).hexdigest()

            # 1. Valid Signature POST
            req = urllib.request.Request(
                f"http://127.0.0.1:{dummy_config.webhook_port}/webhook/instagram",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": valid_sig,
                },
                method="POST",
            )
            with self._open_local(req) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["status"] == "ok"

            assert len(received_messages) == 1
            msg = received_messages[0]
            assert msg.message_id == "mid_test_webhook_01"
            assert msg.sender_id == "user_789"
            assert msg.text == "Hey Zaya, can you help me?"

            # 2. Invalid Signature POST
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{dummy_config.webhook_port}/webhook/instagram",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": "sha256=invalid_hash",
                },
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                self._open_local(bad_req)
            assert exc_info.value.code == 403

        finally:
            server.close()


class TestInstagramHandlerAndWorker:
    @pytest.mark.parametrize("scenario", ["generation_error", "transport_error", "missing_receipt", "takeover", "new_arrival"])
    def test_unconfirmed_reply_keeps_incoming_pending_and_clears_typing(self, mem_store, scenario):
        message = InstagramMessage("first", "chat", "sender", "me", "A question")
        mem_store.save_message(message)
        client = MagicMock()
        client.send_message.return_value = {"success": scenario == "missing_receipt"}

        def generate(*args):
            if scenario == "generation_error":
                raise RuntimeError("provider offline")
            if scenario == "takeover":
                mem_store.set_chat_mode("chat", "manual")
            if scenario == "new_arrival":
                mem_store.save_message(InstagramMessage("second", "chat", "sender", "me", "Follow-up"))
            return {"should_reply": True, "reply": "Hello", "needs_owner": True}

        worker = InstagramReplyWorker(mem_store, client, reply_generator=generate)
        try:
            worker._process_batch("chat", [message])
            history = mem_store.get_conversation("chat")
            assert not history[0]["handled"]
            assert all(row["direction"] == "incoming" for row in history)
            assert client.send_message.call_count == int(scenario in {"transport_error", "missing_receipt"})
            client.send_action.assert_called_with("chat", "typing_off")
        finally:
            worker.close()

    def test_reply_worker_debounces_and_replies(self, mem_store, dummy_config):
        mock_client = MagicMock()
        mock_client.send_message.return_value = {"success": True, "message_id": "out_001"}

        mock_generator = MagicMock()
        mock_generator.return_value = {
            "reply": "Namaste! I am Zaya, Sajan's assistant. How can I help?",
            "needs_owner": False,
            "should_reply": True,
        }

        worker = InstagramReplyWorker(
            store=mem_store,
            client=mock_client,
            reply_generator=mock_generator,
            quiet_seconds=0.1,  # Short debounce for test
        )

        try:
            msg1 = InstagramMessage(
                message_id="mid_b1",
                chat_id="user_burst",
                sender_id="user_burst",
                recipient_id="page",
                text="Hi",
                timestamp=time.time(),
                direction="incoming",
            )
            msg2 = InstagramMessage(
                message_id="mid_b2",
                chat_id="user_burst",
                sender_id="user_burst",
                recipient_id="page",
                text="Are you there?",
                timestamp=time.time(),
                direction="incoming",
            )

            mem_store.save_message(msg1)
            mem_store.save_message(msg2)

            worker.enqueue(msg1)
            worker.enqueue(msg2)

            # Wait for debounce quiet window to drain
            time.sleep(0.3)

            # Verification: combined messages in single call
            mock_generator.assert_called_once()
            args, _ = mock_generator.call_args
            combined_text = args[0]
            assert "Hi" in combined_text
            assert "Are you there?" in combined_text

            # Client should have sent reply once
            mock_client.send_message.assert_called_once_with(
                "user_burst",
                "Namaste! I am Zaya, Sajan's assistant. How can I help?",
            )

            # Check that outgoing message is stored
            history = mem_store.get_conversation("user_burst")
            assert len(history) == 3
            assert history[-1]["direction"] == "outgoing"
            assert history[-1]["ai_generated"] == 1

        finally:
            worker.close()

    def test_worker_skips_reply_if_last_message_is_mine(self, mem_store):
        mock_client = MagicMock(spec=InstagramClient)
        mock_generator = MagicMock(return_value={
            "reply": "Should not be sent",
            "needs_owner": False,
            "should_reply": True,
            "owner_alert_reason": "",
        })

        worker = InstagramReplyWorker(
            store=mem_store,
            client=mock_client,
            reply_generator=mock_generator,
            quiet_seconds=0.1,
        )

        try:
            cid = "user_skip"
            m_in = InstagramMessage(
                message_id="m_in_1",
                chat_id=cid,
                sender_id=cid,
                recipient_id="me",
                text="Hello Sajan",
                timestamp=time.time() - 20,
                direction="incoming",
            )
            mem_store.save_message(m_in)

            # Sajan already replied!
            m_out = InstagramMessage(
                message_id="m_out_1",
                chat_id=cid,
                sender_id="me",
                recipient_id=cid,
                text="Hey, already handled it myself!",
                timestamp=time.time() - 10,
                direction="outgoing",
            )
            mem_store.save_message(m_out)

            # Now enqueue or process batch
            worker._process_batch(cid, [m_in])

            # Client should NOT send any message because last message was mine
            mock_client.send_message.assert_not_called()
        finally:
            worker.close()

    def test_policy_skips_reply_if_last_message_is_mine(self):
        history = [
            {"direction": "incoming", "text": "Are you there?"},
            {"direction": "outgoing", "text": "Yes, I am here right now."},
        ]
        decision = generate_reply("Are you there?", history)
        assert decision["should_reply"] is False
        assert decision["reply"] == ""


class TestInstagramToolAction:
    @patch("actions.instagram.require_owner")
    def test_action_status_and_inbox(self, mock_require, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        with patch("actions.instagram.get_service", return_value=service):
            # Test status
            res = instagram({"action": "status"})
            assert isinstance(res, ToolResult)
            assert res.status == "success"
            assert "Instagram Service" in res.summary

            # Test inbox with empty chats
            res = instagram({"action": "inbox"})
            assert res.status == "success"
            assert len(res.data["chats"]) == 0

            # Add a message to store and query conversation
            msg = InstagramMessage(
                message_id="mid_tool_1",
                chat_id="user_tool",
                sender_id="user_tool",
                recipient_id="me",
                text="Tool test message",
                timestamp=time.time(),
                direction="incoming",
            )
            mem_store.save_message(msg)

            res = instagram({"action": "conversation", "chat": "user_tool"})
            assert res.status == "success"
            assert len(res.data["messages"]) == 1
            assert res.data["messages"][0]["text"] == "Tool test message"

            # Test set_mode
            res = instagram({"action": "set_mode", "chat": "user_tool", "mode": "paused"})
            assert res.status == "success"
            chat = mem_store.get_chat("user_tool")
            assert chat["mode"] == "paused"

    @patch("actions.instagram.require_owner")
    def test_action_send_owner_blocked(self, mock_require, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        with patch("actions.instagram.get_service", return_value=service):
            res = instagram({"action": "send", "chat": "sajancodes", "message": "hello"})
            assert res.status == "failed"
            assert "Sajan's own account" in res.summary

    @patch("actions.instagram.require_owner")
    def test_action_send_uncontacted_handle_guidance(self, mock_require, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        with patch("actions.instagram.get_service", return_value=service):
            res = instagram({"action": "send", "chat": "sargenofffry", "message": "hey"})
            assert res.status == "failed"
            assert "Instagram Business Graph API cannot message public username '@sargenofffry'" in res.summary
            assert "browser_control" in res.summary
            assert "desktop_control" in res.summary

    @patch("actions.instagram.require_owner")
    def test_action_send_numeric_contact_success(self, mock_require, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        with patch("actions.instagram.get_service", return_value=service), \
             patch.object(service.client, "send_message", return_value={"success": True, "message_id": "mid_123"}):
            res = instagram({"action": "send", "chat": "178414000123", "message": "hello there"})
            assert res.status == "success"
            assert "Sent message to Instagram user 178414000123" in res.summary

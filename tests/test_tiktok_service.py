"""Unit tests for Zaya's TikTok integration.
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

from actions.tiktok import tiktok
from core.tool_result import ToolResult
from services.tiktok.client import TikTokClient
from services.tiktok.handler import TikTokReplyWorker
from services.tiktok.models import TikTokComment, TikTokConfig, TikTokContact, TikTokMessage
from services.tiktok.policy import generate_comment_reply, generate_reply
from services.tiktok.service import TikTokService
from services.tiktok.store import TikTokStore
from services.tiktok.webhook import TikTokWebhookServer


@pytest.fixture
def mem_store():
    store = TikTokStore(":memory:")
    yield store
    store.close()


@pytest.fixture
def dummy_config():
    return TikTokConfig(
        client_key="test_client_key_123",
        client_secret="test_secret_abc",
        access_token="test_access_token_xyz",
        verify_token="test_verify_token",
        webhook_port=18086,
        webhook_path="/webhook/tiktok",
        auto_reply=True,
        quiet_seconds=0.1,
    )


class TestTikTokStore:
    def test_save_and_deduplicate_message(self, mem_store):
        msg = TikTokMessage(
            message_id="mid_001",
            chat_id="user_123",
            sender_id="user_123",
            recipient_id="me",
            text="Hello Zaya on TikTok!",
            timestamp=time.time(),
            direction="incoming",
        )
        assert mem_store.save_message(msg) is True
        # Second attempt should be detected as duplicate
        assert mem_store.save_message(msg) is False

    def test_mark_handled(self, mem_store):
        msg = TikTokMessage(
            message_id="mid_002",
            chat_id="user_123",
            sender_id="user_123",
            recipient_id="me",
            text="Test message",
            timestamp=time.time(),
            direction="incoming",
        )
        mem_store.save_message(msg)
        mem_store.mark_handled("mid_002")
        conv = mem_store.get_conversation("user_123")
        assert len(conv) == 1
        assert conv[0]["handled"] == 1

    def test_chat_modes(self, mem_store):
        assert mem_store.set_chat_mode("user_123", "manual") is True
        assert mem_store.set_chat_mode("user_123", "invalid_mode") is False
        chat = mem_store.get_chat("user_123")
        assert chat["mode"] == "manual"

    def test_comments(self, mem_store):
        cmt = TikTokComment(
            comment_id="c_001",
            video_id="v_100",
            user_id="u_200",
            username="fan_1",
            text="Awesome video!",
            timestamp=time.time(),
        )
        assert mem_store.save_comment(cmt) is True
        assert mem_store.save_comment(cmt) is False
        mem_store.mark_comment_handled("c_001", reply_id="rep_999", ai_reply="Thank you!")
        comments = mem_store.get_recent_comments(video_id="v_100")
        assert len(comments) == 1
        assert comments[0]["handled"] == 1
        assert comments[0]["ai_generated_reply"] == "Thank you!"

    def test_contact_upsert_and_resolve(self, mem_store):
        contact = TikTokContact(
            contact_id="user_abc",
            username="sajan_fan",
            display_name="Fan of Sajan",
            saved_name="Top Supporter",
        )
        mem_store.upsert_contact(contact)
        resolved = mem_store.resolve_contact("@sajan_fan")
        assert resolved is not None
        assert resolved["contact_id"] == "user_abc"


class TestTikTokPolicy:
    def test_turn_rule_outgoing(self):
        history = [
            {"direction": "incoming", "text": "Hi"},
            {"direction": "outgoing", "text": "Hello!"},
        ]
        decision = generate_reply("Anyone there?", history)
        assert decision["should_reply"] is False
        assert decision["reply"] == ""

    def test_empty_text(self):
        decision = generate_reply("", [])
        assert decision["should_reply"] is False
        assert decision["reply"] == ""

    def test_fallback_reply(self):
        with patch("core.gemini.as_json", return_value=None):
            decision = generate_reply("Hey Zaya", [])
            assert decision["should_reply"] is True
            assert "Zaya" in decision["reply"]
            assert decision["needs_owner"] is True

    def test_comment_reply_fallback(self):
        with patch("core.gemini.as_json", return_value=None):
            decision = generate_comment_reply("Love this!", username="tech_guy")
            assert decision["should_reply"] is True
            assert "Zaya" in decision["reply"]


class TestTikTokWebhook:
    @staticmethod
    def _open_local(req, timeout=3):
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout)

    def test_get_challenge_handshake(self, dummy_config):
        server = TikTokWebhookServer(dummy_config)
        server.start()
        try:
            time.sleep(0.1)
            url = f"http://127.0.0.1:{dummy_config.webhook_port}{dummy_config.webhook_path}?challenge=tiktok_test_challenge_123&verify_token={dummy_config.verify_token}"
            req = urllib.request.Request(url, method="GET")
            with self._open_local(req, timeout=3) as resp:
                assert resp.status == 200
                assert resp.read().decode("utf-8") == "tiktok_test_challenge_123"
        finally:
            server.stop()

    def test_hmac_signature_validation(self, dummy_config):
        cfg = TikTokConfig(
            client_secret=dummy_config.client_secret,
            webhook_port=18087,
            webhook_path="/webhook/tiktok",
        )
        received_msgs = []
        server = TikTokWebhookServer(cfg, message_callback=lambda m: received_msgs.append(m))
        server.start()
        try:
            time.sleep(0.15)
            url = f"http://127.0.0.1:{cfg.webhook_port}{cfg.webhook_path}"
            payload = {
                "event": "im.direct_message",
                "create_time": time.time(),
                "content": {
                    "message_id": "test_msg_999",
                    "sender_open_id": "user_456",
                    "text": "Hello from TikTok webhook!",
                },
            }
            body = json.dumps(payload).encode("utf-8")
            sig = hmac.new(dummy_config.client_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

            # Valid signature
            req = urllib.request.Request(url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("TikTok-Signature", sig)
            with self._open_local(req, timeout=3) as resp:
                assert resp.status == 200
            assert len(received_msgs) == 1
            assert received_msgs[0].text == "Hello from TikTok webhook!"

            # Invalid signature should be rejected with 403
            req_bad = urllib.request.Request(url, data=body, method="POST")
            req_bad.add_header("Content-Type", "application/json")
            req_bad.add_header("TikTok-Signature", "wrong_signature")
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                self._open_local(req_bad, timeout=3)
            assert exc_info.value.code == 403
        finally:
            server.stop()


class TestTikTokHandler:
    @pytest.mark.parametrize("scenario", ["generation_error", "transport_error", "takeover", "new_arrival"])
    def test_incomplete_batch_never_claims_delivery(self, mem_store, scenario):
        message = TikTokMessage("first", "chat", "sender", "me", "A question")
        mem_store.save_message(message)
        client = MagicMock()
        client.send_direct_message.return_value = {"success": False}
        def generate(**kwargs):
            if scenario == "generation_error":
                raise RuntimeError("offline")
            if scenario == "takeover":
                mem_store.set_chat_mode("chat", "manual")
            if scenario == "new_arrival":
                mem_store.save_message(TikTokMessage("second", "chat", "sender", "me", "Follow-up"))
            return {"should_reply": True, "reply": "Hello"}

        worker = TikTokReplyWorker(mem_store, client, reply_generator=generate)
        try:
            worker._process_chat("chat", [message])
            assert not mem_store.get_conversation("chat")[0]["handled"]
            assert client.send_direct_message.call_count == int(scenario == "transport_error")
        finally:
            worker.close()

    def test_debounced_reply_dispatch(self, mem_store, dummy_config):
        client = TikTokClient(dummy_config)
        sent_replies = []
        with patch.object(client, "send_direct_message", side_effect=lambda recipient_open_id, text: sent_replies.append((recipient_open_id, text)) or {"success": True, "message_id": "out_001"}):
            worker = TikTokReplyWorker(
                store=mem_store,
                client=client,
                reply_generator=lambda **kw: {"reply": "Hi from test!", "should_reply": True, "needs_owner": False},
                quiet_seconds=0.05,
            )
            try:
                msg = TikTokMessage(
                    message_id="m_in_1",
                    chat_id="user_test_99",
                    sender_id="user_test_99",
                    recipient_id="me",
                    text="Hello Zaya",
                    timestamp=time.time(),
                    direction="incoming",
                )
                mem_store.save_message(msg)
                worker.enqueue_message(msg)
                # Wait for debounce
                time.sleep(0.3)
                assert len(sent_replies) == 1
                assert sent_replies[0] == ("user_test_99", "Hi from test!")
            finally:
                worker.close()

    def test_comment_reply_dispatch(self, mem_store, dummy_config):
        client = TikTokClient(dummy_config)
        replied_comments = []
        with patch.object(client, "reply_to_comment", side_effect=lambda comment_id, video_id, text: replied_comments.append((comment_id, text)) or {"success": True, "reply_id": "rep_001"}):
            worker = TikTokReplyWorker(
                store=mem_store,
                client=client,
                comment_reply_generator=lambda **kw: {"reply": "Thanks for watching!", "should_reply": True, "needs_owner": False},
                quiet_seconds=0.05,
            )
            try:
                cmt = TikTokComment(
                    comment_id="c_in_1",
                    video_id="v_100",
                    user_id="user_test_99",
                    username="test_fan",
                    text="Cool clip",
                    timestamp=time.time(),
                )
                mem_store.save_comment(cmt)
                worker.enqueue_comment(cmt)
                time.sleep(0.3)
                assert len(replied_comments) == 1
                assert replied_comments[0] == ("c_in_1", "Thanks for watching!")
            finally:
                worker.close()


class TestTikTokClient:
    def test_auth_url(self, dummy_config):
        client = TikTokClient(dummy_config)
        url = client.get_authorization_url(redirect_uri="https://example.com/callback")
        assert "https://www.tiktok.com/v2/auth/authorize/" in url
        assert "client_key=test_client_key_123" in url
        assert "redirect_uri=https%3A%2F%2Fexample.com%2Fcallback" in url

    def test_send_direct_message_mock(self, dummy_config):
        client = TikTokClient(dummy_config)
        with patch.object(client.session, "post") as mock_post:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.content = b'{"data": {"message_id": "msg_sent_123"}, "error": {"code": "ok"}}'
            mock_resp.json.return_value = {"data": {"message_id": "msg_sent_123"}, "error": {"code": "ok"}}
            mock_post.return_value = mock_resp

            res = client.send_direct_message("user_456", "Hello from Zaya!")
            assert res["success"] is True
            assert res["message_id"] == "msg_sent_123"


class TestTikTokActions:
    @patch("actions.tiktok.require_owner")
    def test_tiktok_action_status_and_sim(self, mock_owner, mem_store, dummy_config):
        service = TikTokService(config=dummy_config, store=mem_store)
        with patch("actions.tiktok.get_service", return_value=service):
            # Test status
            res = tiktok({"action": "status"})
            assert isinstance(res, ToolResult)
            assert res.status == "success"

            # Test simulate message
            res_sim = tiktok({"action": "simulate", "user": "test_fan", "text": "Love your content!"})
            assert res_sim.status == "success"

            # Test inbox
            res_inbox = tiktok({"action": "inbox"})
            assert res_inbox.status == "success"
            assert len(res_inbox.data["chats"]) == 1

            # Test mode change
            res_mode = tiktok({"action": "mode", "chat": "test_fan", "mode": "manual"})
            assert res_mode.status == "success"

            # Test simulate comment
            res_cmt = tiktok({"action": "simulate", "type": "comment", "video_id": "v_123", "text": "Sick setup!"})
            assert res_cmt.status == "success"

            # Test get comments
            res_list_cmt = tiktok({"action": "comments"})
            assert res_list_cmt.status == "success"
            assert len(res_list_cmt.data["comments"]) == 1

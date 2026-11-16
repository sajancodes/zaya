"""Unit tests for Instagram Chat Simulation and Emotional Contact Intelligence.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock, patch

import pytest

from core.tool_result import ToolResult
from services.instagram.chat_simulation import InstagramChatSimulator, RELATIONSHIP_PRESETS
from services.instagram.client import InstagramClient
from services.instagram.models import InstagramConfig, InstagramMessage
from services.instagram.service import InstagramService
from services.instagram.store import InstagramStore
from actions.instagram import instagram


@pytest.fixture
def mem_store():
    store = InstagramStore(":memory:")
    yield store
    store.close()


@pytest.fixture
def dummy_config():
    return InstagramConfig(
        page_access_token="test_page_token",
        instagram_account_id="17841400000000000",
        page_id="140000000000000",
        app_secret="test_secret",
        verify_token="test_verify",
        webhook_port=18086,
    )


class TestInstagramChatSimulation:
    def test_contact_profile_creation_and_defaults(self, mem_store):
        simulator = InstagramChatSimulator(mem_store)
        prof = simulator.get_contact_profile("12345678")

        assert prof["contact_id"] == "12345678"
        assert prof["relationship"] == "Instagram Contact"
        assert prof["emotional_tone"] == "Casual, Friendly"
        assert prof["aliases"] == []

    def test_contact_profile_preset_and_custom_update(self, mem_store):
        simulator = InstagramChatSimulator(mem_store)
        # Update using preset 'friend'
        updated = simulator.update_contact_profile(
            "12345678",
            relationship="friend",
            saved_name="Alex",
            aliases=["lex", "alex_bro"],
            notes="Loves hiking and coding in Rust",
        )

        assert updated["relationship"] == RELATIONSHIP_PRESETS["friend"]["relationship"]
        assert updated["emotional_tone"] == RELATIONSHIP_PRESETS["friend"]["emotional_tone"]
        assert updated["saved_name"] == "Alex"
        assert "lex" in updated["aliases"]
        assert "alex_bro" in updated["aliases"]
        assert "hiking" in updated["notes"]

    def test_identifier_resolution(self, mem_store):
        simulator = InstagramChatSimulator(mem_store)
        mem_store.update_contact(
            contact_id="999888777",
            username="xan.pra",
            name="Xan Pra",
            saved_name="Prashant",
            aliases_json=json.dumps(["prash", "xan"]),
        )

        # Resolve via exact IGSID
        assert mem_store.resolve_contact("999888777") == "999888777"
        # Resolve via @username
        assert mem_store.resolve_contact("@xan.pra") == "999888777"
        # Resolve via plain username
        assert mem_store.resolve_contact("xan.pra") == "999888777"
        # Resolve via saved_name
        assert mem_store.resolve_contact("Prashant") == "999888777"
        # Resolve via alias
        assert mem_store.resolve_contact("prash") == "999888777"

    def test_single_chat_screen_simulation(self, mem_store):
        simulator = InstagramChatSimulator(mem_store)
        cid = "555111"
        mem_store.update_contact(contact_id=cid, username="cool_dev", saved_name="Cool Guy")

        # Save incoming and outgoing messages
        t0 = time.time() - 60
        m1 = InstagramMessage(
            message_id="m1",
            chat_id=cid,
            sender_id=cid,
            recipient_id="17841400000000000",
            text="Hey Sajan, are you free to chat?",
            timestamp=t0,
            direction="incoming",
        )
        mem_store.save_message(m1)

        t1 = time.time() - 30
        m2 = InstagramMessage(
            message_id="m2",
            chat_id=cid,
            sender_id="17841400000000000",
            recipient_id=cid,
            text="Yes bro, tell me!",
            timestamp=t1,
            direction="outgoing",
        )
        mem_store.save_message(m2)

        sim = simulator.simulate(cid, mark_as_seen=False)
        assert sim["chat_id"] == cid
        assert sim["username"] == "cool_dev"
        assert sim["messages_count"] == 2
        assert sim["state"]["awaiting_owner_reply"] is False
        assert sim["state"]["who_spoke_last"] == "owner"
        assert "INSTAGRAM CHAT: Cool Guy" in sim["screen_simulation"]
        assert "Sajan (Zaya): Yes bro, tell me!" in sim["screen_simulation"]

    def test_mark_as_seen_behavior(self, mem_store):
        mock_client = MagicMock(spec=InstagramClient)
        simulator = InstagramChatSimulator(mem_store, mock_client)
        cid = "777222"

        m = InstagramMessage(
            message_id="m_unseen",
            chat_id=cid,
            sender_id=cid,
            recipient_id="17841400000000000",
            text="Unseen question here",
            timestamp=time.time(),
            direction="incoming",
        )
        mem_store.save_message(m)

        chat_before = mem_store.get_chat(cid)
        assert chat_before["unread_count"] == 1

        sim = simulator.simulate(cid, mark_as_seen=True)
        assert sim["state"]["seen_by_owner"] is True
        assert sim["state"]["unseen_count"] == 0

        chat_after = mem_store.get_chat(cid)
        assert chat_after["unread_count"] == 0
        mock_client.send_action.assert_called_with(cid, "mark_seen")

    def test_simulate_all_digest(self, mem_store):
        simulator = InstagramChatSimulator(mem_store)

        for i in range(3):
            cid = f"user_{i}"
            mem_store.update_contact(contact_id=cid, username=f"user_{i}_handle")
            m = InstagramMessage(
                message_id=f"mid_{i}",
                chat_id=cid,
                sender_id=cid,
                recipient_id="17841400000000000",
                text=f"Hello from user {i}",
                timestamp=time.time() - (10 * i),
                direction="incoming",
            )
            mem_store.save_message(m)

        res = simulator.simulate_all()
        assert res["total_chats"] == 3
        assert res["awaiting_reply_count"] == 3
        assert res["total_unseen"] == 3
        assert "INSTAGRAM INBOX DIGEST" in res["digest"]
        assert "@user_0_handle" in res["digest"]


class TestInstagramToolSimulationActions:
    @patch("actions.instagram.require_owner")
    @patch("actions.instagram.get_service")
    def test_tool_simulate_chat(self, mock_get_service, mock_owner, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        mock_get_service.return_value = service

        mem_store.update_contact(contact_id="111222", username="alex")
        m = InstagramMessage(
            message_id="mid1",
            chat_id="111222",
            sender_id="111222",
            recipient_id="17841400000000000",
            text="Testing tool action",
            timestamp=time.time(),
            direction="incoming",
        )
        mem_store.save_message(m)

        res = instagram({"action": "simulate_chat", "chat": "@alex"})
        assert res.status == "success"
        assert "INSTAGRAM CHAT: @alex" in res.summary
        assert res.data["username"] == "alex"

    @patch("actions.instagram.require_owner")
    @patch("actions.instagram.get_service")
    def test_tool_contact_profile_and_update(self, mock_get_service, mock_owner, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        mock_get_service.return_value = service

        mem_store.update_contact(contact_id="333444", username="sarah")

        res_update = instagram({
            "action": "update_contact",
            "chat": "sarah",
            "relationship": "collaborator",
            "notes": "Backend python expert",
        })
        assert res_update.status == "success"
        assert "collaborator" in res_update.data["relationship"]

        res_prof = instagram({"action": "contact_profile", "chat": "sarah"})
        assert res_prof.status == "success"
        assert res_prof.data["notes"] == "Backend python expert"

    @patch("actions.instagram.require_owner")
    @patch("actions.instagram.get_service")
    def test_tool_simulate_all(self, mock_get_service, mock_owner, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        mock_get_service.return_value = service

        res = instagram({"action": "simulate_all"})
        assert res.status == "success"
        assert "INSTAGRAM INBOX DIGEST" in res.summary

    @patch("actions.instagram.require_owner")
    @patch("actions.instagram.get_service")
    def test_tool_mark_seen(self, mock_get_service, mock_owner, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        mock_get_service.return_value = service

        cid = "888999"
        mem_store.update_contact(contact_id=cid, username="mike")
        m = InstagramMessage(
            message_id="m8",
            chat_id=cid,
            sender_id=cid,
            recipient_id="17841400000000000",
            text="Unseen test",
            timestamp=time.time(),
            direction="incoming",
        )
        mem_store.save_message(m)

        res = instagram({"action": "mark_seen", "chat": "@mike"})
        assert res.status == "success"
        assert mem_store.get_chat(cid)["unread_count"] == 0

    @patch("actions.instagram.require_owner")
    @patch("actions.instagram.get_service")
    def test_tool_mark_all_seen_and_watermark(self, mock_get_service, mock_owner, mem_store, dummy_config):
        service = InstagramService(config=dummy_config, store=mem_store)
        mock_get_service.return_value = service

        t_now = time.time()
        for i in range(3):
            cid = f"chat_{i}"
            mem_store.update_contact(contact_id=cid, username=f"user_{i}")
            m = InstagramMessage(
                message_id=f"msg_old_{i}",
                chat_id=cid,
                sender_id=cid,
                recipient_id="17841400000000000",
                text=f"Old message {i}",
                timestamp=t_now - 100,
                direction="incoming",
            )
            mem_store.save_message(m)

        # Before marking seen
        res_before = instagram({"action": "status"})
        assert "3 unread message(s)" in res_before.summary

        # Mark all seen
        res_mark = instagram({"action": "mark_seen", "chat": "all"})
        assert res_mark.status == "success"
        assert "Historical unread backlog cleared" in res_mark.summary

        # Immediately check status
        res_after = instagram({"action": "status"})
        assert "0 unread messages" in res_after.summary
        assert "awaiting a reply" in res_after.summary

        # Check unread action
        res_unread = instagram({"action": "unread"})
        assert res_unread.status == "success"
        assert "0 truly unread messages" in res_unread.summary
        assert len(res_unread.data["seen_unreplied_chats"]) == 3

        # Simulate a new message arriving afterwards
        m_new = InstagramMessage(
            message_id="msg_new_future",
            chat_id="chat_0",
            sender_id="chat_0",
            recipient_id="17841400000000000",
            text="Brand new question",
            timestamp=t_now + 50,
            direction="incoming",
        )
        mem_store.save_message(m_new)

        # Check status again: only the single new message is unread!
        res_future = instagram({"action": "status"})
        assert "1 unread message(s)" in res_future.summary
        assert "awaiting a reply" in res_future.summary

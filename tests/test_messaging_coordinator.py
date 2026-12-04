from __future__ import annotations

from services.messaging import (
    MessageState,
    MessagingCoordinator,
    PlatformIdentity,
    classify_urgency_fast,
    detect_language_mix,
    is_conversation_ending,
    should_introduce_assistant,
)


def _ident(mid: str = "m1", conv: str = "c1", platform: str = "whatsapp") -> PlatformIdentity:
    return PlatformIdentity(
        platform=platform,
        account_id="acct_1",
        conversation_id=conv,
        contact_id="user_1",
        message_id=mid,
    )


def test_unknown_conversation_defaults_to_manual_and_idempotent_ingest():
    coord = MessagingCoordinator(":memory:")
    try:
        accepted, rev1 = coord.ingest_message(_ident("m1"), text="hello")
        assert accepted is True
        assert rev1 == 1
        assert coord.get_mode("whatsapp", "acct_1", "c1") == "manual"

        accepted2, rev2 = coord.ingest_message(_ident("m1"), text="hello")
        assert accepted2 is False
        assert rev2 == 1

        accepted_hist, _ = coord.ingest_message(_ident("m_old"), text="old msg", historical=True)
        assert accepted_hist is True
        assert coord.get_message("whatsapp", "acct_1", "m_old")["state"] == MessageState.INTENTIONALLY_SILENT.value
    finally:
        coord.close()


def test_mandatory_fenced_lease_reconciliation_preserves_unknown_and_terminal_immutability():
    coord = MessagingCoordinator(":memory:")
    try:
        coord.set_mode("whatsapp", "acct_1", "c1", "auto")
        _, rev = coord.ingest_message(_ident("m1"), text="Are you free?")

        token = coord.acquire_lease("whatsapp", "acct_1", "c1", "desktop_1", ttl_seconds=10.0)
        assert token == 1
        assert coord.acquire_lease("whatsapp", "acct_1", "c1", "cloud_1", ttl_seconds=10.0) is None

        # Wrong fence token cannot start generation
        assert coord.begin_generation("whatsapp", "acct_1", "m1", rev, lease_owner="desktop_1", fence_token=999) is False
        assert coord.begin_generation("whatsapp", "acct_1", "m1", rev, lease_owner="desktop_1", fence_token=token) is True

        state = coord.record_decision(
            "whatsapp", "acct_1", "m1",
            expected_revision=rev, lease_owner="desktop_1", fence_token=token,
            should_reply=True, reply_text="On it",
        )
        assert state == MessageState.AUTHORIZED

        assert coord.begin_send("whatsapp", "acct_1", "m1", expected_revision=rev, lease_owner="desktop_1", fence_token=token) is True
        st_no_id = coord.complete_send("whatsapp", "acct_1", "m1", outcome="submitted", provider_message_id=None)
        assert st_no_id == MessageState.DELIVERY_UNKNOWN

        # Missing provider ID during reconciliation preserves DELIVERY_UNKNOWN!
        assert coord.reconcile_delivery("whatsapp", "acct_1", "m1", lambda: None) == MessageState.DELIVERY_UNKNOWN

        # Authoritative provider ID upgrades to SUBMITTED -> DELIVERED
        assert coord.reconcile_delivery("whatsapp", "acct_1", "m1", lambda: ("submitted", "prov_123")) == MessageState.SUBMITTED
        assert coord.confirm_delivery_receipt("whatsapp", "acct_1", "prov_123") is True
        assert coord.get_message("whatsapp", "acct_1", "m1")["state"] == MessageState.DELIVERED.value

        # Terminal state cannot be reopened
        assert coord.record_decision(
            "whatsapp", "acct_1", "m1",
            expected_revision=rev, lease_owner="desktop_1", fence_token=token,
            should_reply=False,
        ) == MessageState.DELIVERED
    finally:
        coord.close()


def test_cross_process_lease_exclusivity_and_restart_recovery(tmp_path):
    db = tmp_path / "msg.db"
    c1 = MessagingCoordinator(db)
    c2 = MessagingCoordinator(db)
    try:
        t1 = c1.acquire_lease("whatsapp", "acct_1", "conv_x", "worker_1", ttl_seconds=15.0)
        assert t1 is not None
        assert c2.acquire_lease("whatsapp", "acct_1", "conv_x", "worker_2", ttl_seconds=15.0) is None
        c1.release_lease("whatsapp", "acct_1", "conv_x", "worker_1", t1)
        t2 = c2.acquire_lease("whatsapp", "acct_1", "conv_x", "worker_2", ttl_seconds=15.0)
        assert t2 is not None and t2 > t1

        c1.set_mode("whatsapp", "acct_1", "conv_y", "auto")
        _, rev = c1.ingest_message(_ident("m_send", conv="conv_y"), text="hi")
        ty = c1.acquire_lease("whatsapp", "acct_1", "conv_y", "worker_1", ttl_seconds=15.0)
        c1.begin_generation("whatsapp", "acct_1", "m_send", rev, lease_owner="worker_1", fence_token=ty)
        c1.record_decision("whatsapp", "acct_1", "m_send", expected_revision=rev, lease_owner="worker_1", fence_token=ty, should_reply=True, reply_text="hello")
        c1.begin_send("whatsapp", "acct_1", "m_send", expected_revision=rev, lease_owner="worker_1", fence_token=ty)
        c1.close()
        c2.close()

        c3 = MessagingCoordinator(db)
        rec = c3.recover_on_restart()
        assert rec["uncertain_sending"] == 1
        assert c3.get_message("whatsapp", "acct_1", "m_send")["state"] == MessageState.DELIVERY_UNKNOWN.value
        c3.close()
    finally:
        pass


def test_multilingual_negated_urgency_and_takeover():
    assert detect_language_mix("Hello how are you") == "en"
    assert detect_language_mix("के छ खबर?") == "ne"
    assert detect_language_mix("Huss thik xa dai") == "ne-Latn"
    assert detect_language_mix("Theek hai bhai kal milte") == "hi-Latn"

    assert is_conversation_ending("huss") is True
    assert is_conversation_ending("ok thanks") is True
    assert should_introduce_assistant([{"direction": "outgoing", "text": "Zaya · Sajan Rai’s AI assistant:\nHello!"}]) is False

    assert classify_urgency_fast("Don't worry it is not urgent")["notify_owner"] is False
    assert classify_urgency_fast("There was an emergency yesterday")["notify_owner"] is False
    assert classify_urgency_fast("Sajan lai bhana turunta call garna!")["notify_owner"] is True

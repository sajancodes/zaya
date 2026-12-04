from __future__ import annotations

import time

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


def test_idempotent_ingestion_and_historical_suppression():
    coord = MessagingCoordinator(":memory:")
    try:
        accepted, rev1 = coord.ingest_message(_ident("m1"), text="hello")
        assert accepted is True
        assert rev1 == 1
        assert coord.get_message("whatsapp", "acct_1", "m1")["state"] == MessageState.PENDING.value

        # Duplicate webhook replay is suppressed
        accepted2, rev2 = coord.ingest_message(_ident("m1"), text="hello")
        assert accepted2 is False
        assert rev2 == 1

        # Historical event is suppressed from auto-reply queue
        accepted_hist, _ = coord.ingest_message(_ident("m_old"), text="old msg", historical=True)
        assert accepted_hist is True
        assert coord.get_message("whatsapp", "acct_1", "m_old")["state"] == MessageState.INTENTIONALLY_SILENT.value
    finally:
        coord.close()


def test_full_delivery_lifecycle_and_receipt_upgrade():
    coord = MessagingCoordinator(":memory:")
    try:
        _, rev = coord.ingest_message(_ident("m1"), text="Are you free?")
        assert coord.begin_generation("whatsapp", "acct_1", "m1", rev) is True
        state = coord.record_decision("whatsapp", "acct_1", "m1", expected_revision=rev, should_reply=True, reply_text="On it")
        assert state == MessageState.AUTHORIZED

        assert coord.begin_send("whatsapp", "acct_1", "m1", expected_revision=rev) is True
        assert coord.get_message("whatsapp", "acct_1", "m1")["state"] == MessageState.SENDING.value

        # Attempting submitted without provider_message_id must not fabricate SUBMITTED
        st_no_id = coord.complete_send("whatsapp", "acct_1", "m1", outcome="submitted", provider_message_id=None)
        assert st_no_id == MessageState.DELIVERY_UNKNOWN

        # Reconcile finds it was actually sent with provider id
        reconciled = coord.reconcile_delivery("whatsapp", "acct_1", "m1", lambda: "prov_123")
        assert reconciled == MessageState.SUBMITTED

        # Receipt upgrades SUBMITTED -> DELIVERED
        assert coord.confirm_delivery_receipt("whatsapp", "acct_1", "prov_123") is True
        assert coord.get_message("whatsapp", "acct_1", "m1")["state"] == MessageState.DELIVERED.value
    finally:
        coord.close()


def test_owner_takeover_and_new_message_cancel_stale_reply():
    coord = MessagingCoordinator(":memory:")
    try:
        _, rev = coord.ingest_message(_ident("m1"), text="First question")
        assert coord.begin_generation("whatsapp", "acct_1", "m1", rev) is True

        # Owner takes over while generating
        new_rev = coord.mark_owner_takeover("whatsapp", "acct_1", "c1")
        assert new_rev > rev
        assert coord.get_message("whatsapp", "acct_1", "m1")["state"] == MessageState.CANCELLED.value

        # Stale decision cannot proceed
        st = coord.record_decision("whatsapp", "acct_1", "m1", expected_revision=rev, should_reply=True, reply_text="stale")
        assert st == MessageState.CANCELLED
    finally:
        coord.close()


def test_atomic_lease_ownership_and_restart_recovery():
    coord = MessagingCoordinator(":memory:")
    try:
        assert coord.acquire_lease("whatsapp", "acct_1", "c1", "desktop_1", ttl_seconds=10.0) is True
        assert coord.acquire_lease("whatsapp", "acct_1", "c1", "cloud_1", ttl_seconds=10.0) is False
        coord.release_lease("whatsapp", "acct_1", "c1", "desktop_1")
        assert coord.acquire_lease("whatsapp", "acct_1", "c1", "cloud_1", ttl_seconds=10.0) is True

        _, rev1 = coord.ingest_message(_ident("m_gen", conv="c2"), text="hi")
        coord.begin_generation("whatsapp", "acct_1", "m_gen", rev1)

        _, rev2 = coord.ingest_message(_ident("m_send", conv="c3"), text="hi")
        coord.begin_generation("whatsapp", "acct_1", "m_send", rev2)
        coord.record_decision("whatsapp", "acct_1", "m_send", expected_revision=rev2, should_reply=True, reply_text="hello")
        coord.begin_send("whatsapp", "acct_1", "m_send", expected_revision=rev2)

        rec = coord.recover_on_restart()
        assert rec["requeued_generating"] == 1
        assert rec["uncertain_sending"] == 1
        assert coord.get_message("whatsapp", "acct_1", "m_gen")["state"] == MessageState.PENDING.value
        assert coord.get_message("whatsapp", "acct_1", "m_send")["state"] == MessageState.DELIVERY_UNKNOWN.value
    finally:
        coord.close()


def test_multilingual_conversation_intelligence_and_alerts():
    assert detect_language_mix("Hello how are you") == "en"
    assert detect_language_mix("के छ खबर?") == "ne"
    assert detect_language_mix("Huss thik xa dai") == "ne-Latn"
    assert detect_language_mix("Theek hai bhai kal milte") == "hi-Latn"

    assert is_conversation_ending("huss") is True
    assert is_conversation_ending("thik xa!!") is True
    assert is_conversation_ending("ok thanks") is True
    assert is_conversation_ending("Can you send the file?") is False

    assert should_introduce_assistant([{"direction": "incoming", "text": "hi"}]) is True
    assert should_introduce_assistant([{"direction": "outgoing", "text": "Zaya · Sajan Rai’s AI assistant:\nHello!"}]) is False

    urg = classify_urgency_fast("Sajan lai bhana turunta call garna!")
    assert urg["notify_owner"] is True
    assert urg["score"] >= 85

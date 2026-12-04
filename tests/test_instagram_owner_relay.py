from __future__ import annotations

import time
from core.proactive_manager import ProactiveManager
from services.instagram.models import InstagramContact, InstagramMessage
from services.instagram.store import InstagramStore
from services.messaging.conversation import classify_urgency_fast, is_pass_along_call_request
from services.whatsapp.store import WhatsAppStore


def test_pass_along_call_requests_multilingual():
    phrases = [
        "Tell him to call me.",
        "Ask him to call when he's free.",
        "Free bhayesi call garna bhana hai.",
        "Sajan lai phone garna bhandeu.",
        "Usko bolna mujhe call kare.",
    ]
    for text in phrases:
        assert is_pass_along_call_request(text) is True, f"Missed pass-along: {text!r}"
        res = classify_urgency_fast(text)
        assert res["notify_owner"] is True
        assert res["score"] >= 90

    normal = classify_urgency_fast("hey bro what are you up to today?")
    assert normal["notify_owner"] is False


def test_instagram_owner_relay_dedup_and_restart_recovery(tmp_path):
    wa_store = WhatsAppStore(str(tmp_path / "wa.db"))
    ig_db = str(tmp_path / "ig.db")
    ig_store = InstagramStore(ig_db)
    ig_store.update_contact("ig_user_1", username="rohan_k", name="Rohan")
    ig_store.save_message(
        InstagramMessage(
            message_id="mid_1",
            chat_id="ig_user_1",
            sender_id="ig_user_1",
            recipient_id="me",
            direction="incoming",
            text="Free bhayesi call garna bhana hai.",
            timestamp=time.time(),
        )
    )
    assert ig_store.record_alert("ig_alert_mid_1", "ig_user_1", "mid_1", "Explicit call-back request") is True
    # Duplicate insert must be ignored
    assert ig_store.record_alert("ig_alert_mid_1", "ig_user_1", "mid_1", "Explicit call-back request") is False

    mgr = ProactiveManager(wa_store)
    relay = mgr.next_relay(instagram_store=ig_store)
    assert relay is not None
    assert relay["platform"] == "instagram"
    assert relay["summary"] == "Sir, Rohan has asked you to call them when you're free."

    # Before delivery, reopening store recovers the undelivered alert
    ig_store_restarted = InstagramStore(ig_db)
    relay2 = mgr.next_relay(instagram_store=ig_store_restarted)
    assert relay2 is not None
    assert relay2["ids"] == ["ig_alert_mid_1"]

    # After marking delivered, it must not announce again
    mgr.delivered(relay2, instagram_store=ig_store_restarted)
    assert mgr.next_relay(instagram_store=ig_store_restarted) is None

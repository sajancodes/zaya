from __future__ import annotations

from datetime import datetime, timezone, timedelta

from memory.unified_memory import UnifiedCategory, UnifiedMemoryService


def test_episodic_temporal_sandwich_recall_across_restart(tmp_path):
    db = tmp_path / "unified_mem.db"
    tz = timezone(timedelta(hours=5, minutes=45))
    day_told = datetime(2026, 12, 4, 10, 0, tzinfo=tz)

    svc = UnifiedMemoryService(db)
    stored = svc.learn_from_interaction("I ate a sandwich yesterday.", reference_dt=day_told)
    assert len(stored) == 1
    svc.close()

    # Simulate process restart and query next day
    svc2 = UnifiedMemoryService(db)
    try:
        res = svc2.retrieve("What did I eat yesterday?", reference_dt=day_told)
        assert res["abstain"] is False
        assert any("sandwich" in it["content"].lower() for it in res["items"])
        assert res["items"][0]["event_date"] == "2026-12-03"
    finally:
        svc2.close()


def test_correction_supersedes_old_fact():
    svc = UnifiedMemoryService(":memory:")
    try:
        svc.learn_from_interaction("My favorite editor is VS Code.")
        svc.learn_from_interaction("Actually my favorite editor is Neovim.")
        res = svc.retrieve("favorite editor")
        assert len(res["items"]) == 1
        assert "Neovim" in res["items"][0]["content"]
        assert res["items"][0]["revision"] == 2
    finally:
        svc.close()


def test_sensitive_data_and_assistant_guess_rejected():
    svc = UnifiedMemoryService(":memory:")
    try:
        # API key / secret must not be persisted
        ids = svc.learn_from_interaction("I use sk-proj-abcdefghijklmnopqrstuvwxyz1234567890 for OpenAI.")
        assert ids == []
        # Assistant guesses must never be stored as confirmed owner facts
        assert svc.store(
            category=UnifiedCategory.SEMANTIC,
            subject_key="guess:food",
            content="Owner probably likes sushi",
            source="assistant_guess",
        ) is None
    finally:
        svc.close()


def test_live_telemetry_query_abstains_from_stale_memory():
    svc = UnifiedMemoryService(":memory:")
    try:
        svc.store(
            category=UnifiedCategory.WORKING,
            subject_key="cpu_note",
            content="CPU usage was 95% last Tuesday.",
        )
        res = svc.retrieve("What is my current CPU usage right now?")
        assert res["abstain"] is True
        assert res["reason"] == "live_telemetry_requires_authoritative_source"
        assert res["items"] == []
    finally:
        svc.close()

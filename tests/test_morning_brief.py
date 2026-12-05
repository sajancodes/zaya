from datetime import datetime, timedelta
import json
import sqlite3

from core.morning_brief import (
    build_briefing_prompt,
    format_briefing_panel,
    gather_morning_brief_context,
)


def test_gather_morning_brief_context_collects_recent_and_today(tmp_path):
    mem = tmp_path / "memory"
    mem.mkdir()
    now = datetime(2026, 12, 5, 7, 15, 0)

    # Calendar events: one today, one yesterday
    (mem / "calendar_events.json").write_text(
        json.dumps([
            {"title": "Old sync", "start": "2026-12-04 10:00", "end": "2026-12-04 10:30"},
            {"title": "Sync meeting", "start": "2026-12-05 08:13", "end": "2026-12-05 08:43"},
        ]),
        encoding="utf-8",
    )

    # Reminders DB: one pending today, one completed yesterday, one cancelled
    rdb = sqlite3.connect(mem / "reminders.db")
    rdb.execute(
        "CREATE TABLE reminders (id TEXT PRIMARY KEY, message TEXT, due_at REAL, "
        "created_at REAL, cancelled_at REAL, voice_queued_at REAL, desktop_notified_at REAL)"
    )
    rdb.execute(
        "INSERT INTO reminders VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("1", "Submit report", (now + timedelta(hours=2)).timestamp(), now.timestamp(), None, None, None),
    )
    rdb.execute(
        "INSERT INTO reminders VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("2", "Go to school", (now - timedelta(hours=19)).timestamp(), now.timestamp(), None, (now - timedelta(hours=18)).timestamp(), None),
    )
    rdb.execute(
        "INSERT INTO reminders VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("3", "Cancelled item", (now + timedelta(hours=1)).timestamp(), now.timestamp(), now.timestamp(), None, None),
    )
    rdb.commit()
    rdb.close()

    # Missions: one active, one cancelled
    (mem / "missions.json").write_text(
        json.dumps({
            "missions": [
                {"goal": "Finish API refactor", "status": "in_progress"},
                {"goal": "Old test", "status": "cancelled"},
            ]
        }),
        encoding="utf-8",
    )

    # Quick notes DB
    ndb = sqlite3.connect(mem / "quick_notes.db")
    ndb.execute(
        "CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, "
        "title TEXT, content TEXT, tags TEXT, pinned INTEGER DEFAULT 0)"
    )
    ndb.execute(
        "INSERT INTO notes (created_at, title, content, tags, pinned) VALUES (?, ?, ?, ?, ?)",
        ("2026-12-04 08:41 AM", "Future Self", "A record of goals and independence.", "", 1),
    )
    ndb.commit()
    ndb.close()

    ctx = gather_morning_brief_context(
        now=now,
        memory_dir=mem,
        repo_dir=tmp_path,
        memory_data={"sessions": [{"date": "2026-12-04", "summary": "Fixed audio output switching."}]},
    )

    assert ctx["date"] == "2026-12-05"
    assert ctx["calendar_today"] == [{"time": "08:13", "end": "08:43", "title": "Sync meeting"}]
    assert len(ctx["pending_reminders"]) == 1
    assert ctx["pending_reminders"][0]["message"] == "Submit report"
    assert ctx["completed_reminders"] == ["Go to school"]
    assert ctx["active_missions"] == [{"goal": "Finish API refactor", "status": "in_progress"}]
    assert ctx["quick_notes"][0]["title"] == "Future Self"
    assert ctx["recent_sessions"] == ["2026-12-04: Fixed audio output switching."]

    panel = format_briefing_panel(ctx, news_text="1. Headline A")
    assert "WHAT YOU DID RECENTLY:" in panel
    assert "Go to school" in panel
    assert "WHAT YOU HAVE TO DO TODAY:" in panel
    assert "Sync meeting" in panel
    assert "Submit report" in panel
    assert "Finish API refactor" in panel
    assert "TOP WORLD NEWS:" in panel

    prompt = build_briefing_prompt(ctx, "1. Headline A", " Speak in English.")
    assert "[BRIEFING]" in prompt
    assert "Sync meeting" in prompt
    assert "Headline A" in prompt

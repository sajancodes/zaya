"""Morning briefing context aggregator and formatter for Zaya.

Collects what the owner recently did (git commits, session summaries,
completed reminders) and what they have to do today (calendar events,
pending/due reminders, active missions, pinned/recent quick notes) so
the startup morning brief delivers an actionable day overview alongside news.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

from core.runtime_paths import get_app_root, mutable_path


def _default_memory_dir() -> Path:
    return get_app_root() / "memory"


def _resolve_memory_file(memory_dir: Path | None, filename: str) -> Path:
    if memory_dir is not None:
        return Path(memory_dir) / filename
    return mutable_path(_default_memory_dir() / filename)


def _recent_git_commits(repo_dir: Path, since_hours: int = 48, limit: int = 5) -> list[str]:
    if not (repo_dir / ".git").exists():
        return []
    try:
        res = subprocess.run(
            [
                "git",
                "-C",
                str(repo_dir),
                "log",
                f"--since={since_hours} hours ago",
                f"-n{limit}",
                "--format=%s",
            ],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def _load_json_safe(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _gather_calendar(cal_path: Path, today_str: str) -> list[dict[str, str]]:
    data = _load_json_safe(cal_path)
    if not isinstance(data, list):
        return []
    events: list[dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        start = str(item.get("start") or "")
        if not start.startswith(today_str):
            continue
        end = str(item.get("end") or "")
        events.append({
            "time": start[11:16] if len(start) >= 16 else "All day",
            "end": end[11:16] if len(end) >= 16 else "",
            "title": str(item.get("title") or "Untitled event").strip(),
        })
    events.sort(key=lambda e: (e["time"] != "All day", e["time"]))
    return events


def _gather_reminders(db_path: Path, now: datetime) -> tuple[list[dict[str, str]], list[str]]:
    if not db_path.exists():
        return [], []
    pending: list[dict[str, str]] = []
    completed_recent: list[str] = []
    now_ts = now.timestamp()
    end_of_today_ts = now.replace(hour=23, minute=59, second=59, microsecond=999999).timestamp()
    recent_cutoff_ts = (now - timedelta(hours=36)).timestamp()

    try:
        con = sqlite3.connect(str(db_path), timeout=2)
        con.row_factory = sqlite3.Row
        try:
            # Separate bounded queries: one oldest-first LIMIT 50 let old
            # overdues crowd out today's tasks and recent completions alike.
            pending_rows = con.execute(
                "SELECT message, due_at FROM reminders WHERE cancelled_at IS NULL "
                "AND voice_queued_at IS NULL AND desktop_notified_at IS NULL AND due_at<=? "
                "ORDER BY due_at ASC LIMIT 50", (end_of_today_ts,)).fetchall()
            completed_rows = con.execute(
                "SELECT message FROM reminders WHERE cancelled_at IS NULL "
                "AND COALESCE(voice_queued_at, desktop_notified_at) >= ? "
                "ORDER BY COALESCE(voice_queued_at, desktop_notified_at) DESC LIMIT 50",
                (recent_cutoff_ts,)).fetchall()
        finally:
            con.close()
    except Exception:
        return [], []

    for r in pending_rows:
        msg = str(r["message"] or "").strip()
        if not msg:
            continue
        due_at = float(r["due_at"] or 0)
        due_dt = datetime.fromtimestamp(due_at)
        pending.append({
            "due": due_dt.strftime("%Y-%m-%d %H:%M"),
            "overdue": "yes" if due_at < now_ts else "no",
            "message": msg,
        })
    for r in completed_rows:
        msg = str(r["message"] or "").strip()
        if msg:
            completed_recent.append(msg)
    return pending[:8], completed_recent[:5]


def _gather_active_missions(missions_path: Path) -> list[dict[str, str]]:
    data = _load_json_safe(missions_path)
    if not isinstance(data, dict):
        return []
    missions = data.get("missions")
    if not isinstance(missions, list):
        return []
    active_states = {"pending", "running", "in_progress", "waiting_confirmation"}
    out: list[dict[str, str]] = []
    for m in missions:
        if not isinstance(m, dict):
            continue
        status = str(m.get("status") or "").lower().strip()
        if status in active_states:
            out.append({
                "goal": str(m.get("goal") or "").strip(),
                "status": status,
            })
    return out[:5]


def _gather_quick_notes(notes_db_path: Path, now: datetime) -> list[dict[str, str]]:
    if not notes_db_path.exists():
        return []
    try:
        con = sqlite3.connect(str(notes_db_path), timeout=2)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT title, content, pinned, created_at FROM notes "
                "ORDER BY pinned DESC, id DESC LIMIT 5"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return []

    notes: list[dict[str, str]] = []
    for r in rows:
        title = str(r["title"] or "Note").strip()
        content = str(r["content"] or "").strip()
        if not content:
            continue
        notes.append({
            "title": title,
            "content": content[:140],
            "pinned": "yes" if r["pinned"] else "no",
        })
    return notes[:3]


def gather_morning_brief_context(
    now: datetime | None = None,
    memory_dir: Path | None = None,
    repo_dir: Path | None = None,
    memory_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Gather local context for the morning briefing."""
    now = now or datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    repo = Path(repo_dir) if repo_dir is not None else get_app_root()

    commits = _recent_git_commits(repo)
    cal_events = _gather_calendar(_resolve_memory_file(memory_dir, "calendar_events.json"), today_str)
    pending_reminders, completed_reminders = _gather_reminders(
        _resolve_memory_file(memory_dir, "reminders.db"), now
    )
    active_missions = _gather_active_missions(_resolve_memory_file(memory_dir, "missions.json"))
    quick_notes = _gather_quick_notes(_resolve_memory_file(memory_dir, "quick_notes.db"), now)

    sessions: list[str] = []
    if isinstance(memory_data, dict):
        raw_sessions = memory_data.get("sessions", [])
        if isinstance(raw_sessions, list):
            for s in raw_sessions[-2:]:
                if isinstance(s, dict) and s.get("summary"):
                    sessions.append(f"{s.get('date', '')}: {str(s['summary']).strip()}".strip(": "))

    return {
        "date": today_str,
        "time": now.strftime("%H:%M"),
        "recent_commits": commits,
        "recent_sessions": sessions,
        "completed_reminders": completed_reminders,
        "calendar_today": cal_events,
        "pending_reminders": pending_reminders,
        "active_missions": active_missions,
        "quick_notes": quick_notes,
    }


def format_briefing_panel(context: dict[str, Any], news_text: str = "") -> str:
    """Format the morning briefing for display in the UI content panel."""
    sections: list[str] = [f"MORNING BRIEFING — {context.get('date', '')} ({context.get('time', '')})"]

    did_lines: list[str] = []
    for c in context.get("recent_commits", []):
        did_lines.append(f"• Commit: {c}")
    for r in context.get("completed_reminders", []):
        did_lines.append(f"• Completed reminder: {r}")
    for s in context.get("recent_sessions", []):
        did_lines.append(f"• Session: {s}")
    sections.append("WHAT YOU DID RECENTLY:\n" + ("\n".join(did_lines) if did_lines else "• No recent logged activity."))

    todo_lines: list[str] = []
    for ev in context.get("calendar_today", []):
        span = f"{ev['time']}–{ev['end']}" if ev.get("end") else ev["time"]
        todo_lines.append(f"• [Calendar {span}] {ev['title']}")
    for rem in context.get("pending_reminders", []):
        tag = "Overdue reminder" if rem.get("overdue") == "yes" else "Reminder"
        todo_lines.append(f"• [{tag} {rem['due']}] {rem['message']}")
    for m in context.get("active_missions", []):
        todo_lines.append(f"• [Mission ({m['status']})] {m['goal']}")
    for n in context.get("quick_notes", []):
        prefix = "Pinned note" if n.get("pinned") == "yes" else "Note"
        todo_lines.append(f"• [{prefix}] {n['title']}: {n['content']}")
    sections.append("WHAT YOU HAVE TO DO TODAY:\n" + ("\n".join(todo_lines) if todo_lines else "• No scheduled events or pending tasks."))

    if news_text and not news_text.startswith(("No news found", "Search failed", "Please provide")):
        sections.append(f"TOP WORLD NEWS:\n{news_text}")

    return "\n\n".join(sections)


def build_briefing_prompt(context: dict[str, Any], news_text: str, lang_clause: str) -> str:
    """Build the Phase 2 Gemini Live prompt combining recent work, today's plan, and news."""
    panel_text = format_briefing_panel(context, news_text="")
    has_news = bool(news_text) and not news_text.startswith(("No news found", "Search failed", "Please provide"))

    parts = [
        f"[BRIEFING] Here is the owner's morning summary:\n{panel_text}\n",
    ]
    if has_news:
        parts.append(f"Today's top news headlines:\n{news_text}\n")
        parts.append(
            "Deliver a crisp spoken morning briefing: "
            "(1) briefly mention what the owner recently worked on or completed, "
            "(2) tell them what they have on their schedule/tasks today and suggest a clear plan for the day, "
            "(3) summarize ONE top news headline in one sentence, and "
            "note that the full plan and news are displayed on screen. "
            f"Keep it concise and natural. Do not call any tools.{lang_clause}"
        )
    else:
        parts.append(
            "Deliver a crisp spoken morning briefing: "
            "(1) briefly mention what the owner recently worked on or completed, "
            "(2) tell them what they have on their schedule/tasks today and suggest a clear plan for the day, "
            "and note that news could not be fetched right now while the full plan is on screen. "
            f"Keep it concise and natural. Do not call any tools.{lang_clause}"
        )
    return "\n".join(parts)

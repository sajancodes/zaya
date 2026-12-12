"""Local, read-only answers for authenticated owner requests."""
from __future__ import annotations

from datetime import datetime
import re

from core.execution_policy import require_owner


def normalized_query(text: str) -> str:
    query = " ".join(text.casefold().strip(" .!?").split())
    return re.sub(r"^(?:hey )?zaya[, ]+", "", query).removeprefix("please ")


def brief_kind(text: str) -> str:
    query = normalized_query(text)
    if query in {"what's on my plate", "what is on my plate", "what needs my attention",
                 "what's pending", "what is pending", "give me a briefing", "daily briefing"}:
        return "briefing"
    if query in {"list reminders", "my reminders", "show my reminders", "what are my reminders",
                 "what's my next reminder", "what is my next reminder"}:
        return "next" if "next reminder" in query else "reminders"
    return ""


def owner_brief(kind: str) -> str:
    from core.reminders import get_reminders

    require_owner()
    lines = []
    if kind == "briefing":
        from core.mission_supervisor import get_supervisor
        from core.task_runtime import get_runtime

        supervisor = get_supervisor()
        for ident in supervisor.control_targets("status")[:5]:
            mission = supervisor.get_mission(ident)
            if mission:
                lines.append(f"{ident} · {mission.status.replace('_', ' ')} · {mission.goal[:100]}")
        waiting = [task for task in get_runtime().list() if task.state == "waiting_confirmation"]
        if waiting:
            lines.append(f"Awaiting confirmation: {len(waiting)}.")
    reminders = get_reminders().upcoming(1 if kind == "next" else 5)
    for item in reminders:
        due = datetime.fromtimestamp(item["due_at"]).strftime("%a %d %b, %H:%M")
        prefix = "Overdue" if item["state"] == "due" else "Reminder"
        lines.append(f"{prefix} · {due} · {item['message'][:200]}")
    if lines:
        return "\n".join(lines)
    if kind == "briefing":
        return "No pending missions, confirmations or reminders."
    return "No pending reminders."


def offline_answer(text: str, bridge, *, default: str | None = None) -> str:
    """Run a limited set of read-only reflexes without model inference."""
    from core.fast_reflex import fast_reflex
    from core.execution_policy import get_trust

    require_owner()
    query = normalized_query(text)
    if query.startswith(("what do you remember about ", "recall ")):
        topic = query.removeprefix("what do you remember about ").removeprefix("recall ")
        return bridge.owner_memory_context(topic, get_trust()) or "I found no matching saved facts."
    intent, confidence = fast_reflex.match(query)
    if confidence >= 0.88 and intent in {
        "TIME_QUERY", "DATE_QUERY", "BATTERY_QUERY", "SYSTEM_HEALTH_QUERY",
        "SYSTEM_UPTIME_QUERY", "DISK_SPACE_QUERY", "TOP_CPU_QUERY", "NOT_RESPONDING_QUERY",
    }:
        return fast_reflex.execute_intent(intent).ack
    if default is not None:
        return default
    return ("Voice service disconnected. Try 'what needs my attention', 'run health check', "
            "'list missions', 'battery status', 'what time is it' or 'recall <topic>'.")

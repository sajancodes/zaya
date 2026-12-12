"""Owner tool for managing multi-step autonomous background missions."""
from __future__ import annotations

import re

from core.execution_policy import require_owner
from core.mission_supervisor import get_supervisor
from core.tool_result import ToolResult


def parse_mission_command(text: str) -> dict | None:
    """Recognize explicit desktop commands without consulting a provider."""
    command = " ".join(text.casefold().strip(" .!?").split())
    command = re.sub(r"^(?:hey )?zaya[, ]+", "", command).removeprefix("please ")
    command = re.sub(r"^(pause|cancel|resume|continue) (?:the|my) mission", r"\1 mission", command)
    if command in {"run health check", "check system health", "start system health check"}:
        return {"action": "start", "goal": "check system health"}
    if command in {"list missions", "show missions", "show my missions"}:
        return {"action": "list", "limit": 5}
    match = re.fullmatch(
        r"(mission status|status of mission|cancel mission|pause mission|continue mission|resume mission)"
        r"(?: (m-[a-f0-9]{8}))?", command)
    if not match:
        return None
    verb, mission_id = match.groups()
    action = {"cancel mission": "cancel", "pause mission": "pause", "continue mission": "continue",
              "resume mission": "continue"}.get(verb, "status")
    return {"action": action, "mission_id": mission_id or ""}


def mission_control(parameters: dict, *, owner_request: str | None = None, **_kwargs) -> ToolResult:
    try:
        require_owner()
    except PermissionError:
        return ToolResult("failed", "Only the owner can execute background missions.", {"denied": True})

    supervisor = get_supervisor()
    action = str(parameters.get("action") or "status").lower().strip()
    goal = str(owner_request or parameters.get("goal") or "").strip()
    mission_id = str(parameters.get("mission_id") or "").strip()

    try:
        if action in {"cancel", "pause", "continue"} and not mission_id:
            targets = supervisor.control_targets(action)
            if not targets:
                return ToolResult("failed", f"No mission available to {action}.")
            if len(targets) > 1:
                return ToolResult("ambiguous", f"Which mission should I {action}? " + ", ".join(targets[:5]),
                                  {"mission_ids": targets})
            mission_id = targets[0]
        if action == "start":
            if not goal:
                return ToolResult("failed", "Missing required 'goal' parameter to start a mission.")
            mission = supervisor.start_mission(goal)
            return ToolResult(
                "started",
                f"Mission {mission.id} planned and started in background ({len(mission.steps)} steps).",
                {"mission": mission.public(), "progress_message": "I've started the background mission and will report each meaningful milestone."},
                side_effect=True,
            )

        elif action == "status":
            if mission_id:
                m = supervisor.get_mission(mission_id)
            else:
                m = supervisor.latest_mission()

            if m is None:
                return ToolResult("success", "No active or recent missions found.", {"mission": None})

            summary = f"Mission {m.id} ({m.goal[:60]}): {m.status} (step {m.current_step}/{len(m.steps)})."
            if m.pause_requested:
                summary += " Pause pending after this step."
            if m.error:
                summary += f" Error: {m.error}"
            elif m.summary:
                summary += f" {m.summary}"

            return ToolResult("success", summary, {"mission": m.public()})

        elif action in {"cancel", "pause"}:
            if action == "pause":
                return supervisor.pause_mission(mission_id)
            ok = supervisor.cancel_mission(mission_id)
            if ok:
                return ToolResult("success", f"Mission {mission_id} cancelled.", {"cancelled": True}, side_effect=True)
            return ToolResult("failed", f"Mission {mission_id} is missing or already finished.", {"cancelled": False})

        elif action == "list":
            limit = max(1, min(50, int(parameters.get("limit", 10))))
            missions = supervisor.list_missions(limit=limit)
            return ToolResult(
                "success",
                "\n".join(f"{m['id']} · {m['status']} · {m['goal'][:80]}" for m in missions)
                or "No missions found.",
                {"missions": missions},
            )

        elif action == "continue":
            approved = parameters.get("approved", True) is True
            return supervisor.continue_mission(mission_id, approved=approved)

        else:
            return ToolResult("failed", f"Unknown mission action: '{action}'. Use start, status, pause, cancel, list, or continue.")

    except Exception as e:
        return ToolResult("failed", f"Mission control error: {e}")


TOOL = {
    "name": "mission_control",
    "description": "Plan, supervise, inspect, pause, continue, and cancel bounded multi-step autonomous background missions with verification checks.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "enum": ["start", "status", "pause", "cancel", "list", "continue"]},
            "goal": {"type": "STRING", "description": "The objective to plan and execute when action='start'."},
            "mission_id": {"type": "STRING", "description": "Optional specific mission ID for status, cancellation, or continue."},
            "approved": {"type": "BOOLEAN", "description": "Whether to approve pending confirmation when action='continue' (default True)."},
            "limit": {"type": "INTEGER", "description": "Maximum missions to return when action='list'."},
        },
        "required": ["action"],
    },
    "handler": mission_control,
}

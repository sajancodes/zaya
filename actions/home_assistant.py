"""Home Assistant control action for Zaya.

Created and developed by Sajan Rai.

Lets Zaya query and control a real Home Assistant instance (lights, switches,
locks, climate, covers, media players…) over its REST API. Service calls are
allowlisted in core/home_assistant.py; arbitrary scripts/automations are
refused. Configuration lives in config/home_assistant.json or the
ZAYA_HA_URL / ZAYA_HA_TOKEN environment variables.
"""
from __future__ import annotations

from core.execution_policy import require_owner
from core.home_assistant import get_home_assistant
from core.tool_result import ToolResult


def home_assistant(parameters: dict, **_kwargs) -> ToolResult:
    require_owner()
    params = parameters or {}
    action = str(params.get("action") or "status").lower().strip()
    client = get_home_assistant()

    if action == "status":
        if not client.configured:
            return ToolResult("failed", "Home Assistant is not configured. Set ZAYA_HA_URL/ZAYA_HA_TOKEN or config/home_assistant.json.")
        ok = client.ping()
        return ToolResult("success" if ok else "partial",
                          f"Home Assistant at {client.base_url} is {'reachable' if ok else 'unreachable'}.",
                          {"configured": True, "reachable": ok, "base_url": client.base_url})

    if not client.configured:
        return ToolResult("failed", "Home Assistant is not configured. Set ZAYA_HA_URL/ZAYA_HA_TOKEN or config/home_assistant.json.")

    try:
        if action in ("entities", "list", "list_entities"):
            domain = str(params.get("domain") or "").strip().lower() or None
            items = client.states(domain)
            names = ", ".join(f"{i['name']} ({i['entity_id']})" for i in items[:20])
            return ToolResult("success", f"Found {len(items)} Home Assistant entities. {names}".strip(),
                              {"entities": items, "count": len(items)})

        if action in ("get_state", "state"):
            entity_id = str(params.get("entity_id") or "").strip()
            if not entity_id:
                return ToolResult("failed", "entity_id is required.")
            data = client.get_state(entity_id)
            if data is None:
                return ToolResult("failed", f"No such entity '{entity_id}' (or Home Assistant unreachable).")
            return ToolResult("success", f"{entity_id} is {data.get('state')}.",
                              {"entity_id": entity_id, "state": data.get("state"),
                               "attributes": data.get("attributes") or {}})

        if action in ("call", "call_service", "service", "turn_on", "turn_off", "toggle"):
            entity_id = str(params.get("entity_id") or "").strip()
            if not entity_id:
                return ToolResult("failed", "entity_id is required.")
            domain = str(params.get("domain") or entity_id.split(".")[0]).strip().lower()
            service = str(params.get("service") or "").strip().lower()
            if action in ("turn_on", "turn_off", "toggle"):
                service = action
            if not service:
                return ToolResult("failed", "service is required (e.g. turn_on).")
            data = params.get("data") if isinstance(params.get("data"), dict) else None
            result = client.call_service(domain, service, entity_id, data)
            return ToolResult("success", f"{domain}.{service} called for {entity_id}.",
                              result, side_effect=True)
    except ValueError as e:
        return ToolResult("failed", str(e))
    except RuntimeError as e:
        return ToolResult("failed", str(e))

    return ToolResult("failed", f"Unknown home_assistant action '{action}'. Use status, entities, get_state, or call.")


TOOL = {
    "name": "home_assistant",
    "description": (
        "Control a real Home Assistant instance: list entities, read states, "
        "turn lights/switches/covers on or off, lock doors, set climate. "
        "Use action='status' first if unsure it is configured. Service calls "
        "are allowlisted (light/switch/cover/climate/fan/media_player/lock/"
        "siren/vacuum/humidifier domains); scripts and shell commands are refused."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "status | entities | get_state | call | turn_on | turn_off | toggle"},
            "entity_id": {"type": "STRING", "description": "e.g. light.living_room"},
            "domain": {"type": "STRING", "description": "Optional entity domain filter, e.g. light"},
            "service": {"type": "STRING", "description": "HA service name, e.g. turn_on"},
            "data": {"type": "OBJECT", "description": "Optional service data (brightness, temperature, …)"},
        },
        "required": ["action"],
    },
    "handler": home_assistant,
}

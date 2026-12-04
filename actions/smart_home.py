"""Smart Home IoT Automation Action for Zaya.
Created and developed by Sajan Rai.

Controls smart home lights, switches, climate control, and appliances across
Tuya LAN (low latency) with Tuya Cloud (Smart Life) fallback, Home Assistant,
and local simulated devices.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from core.execution_policy import require_owner
from core.iot_bridge import get_iot_bridge
from core.tool_result import ToolResult
from core.tuya_cloud import TuyaAPIError, save_tuya_config


def smart_home(parameters: dict[str, Any], **_kwargs) -> ToolResult:
    """Execute smart home device control, Tuya Cloud sync, or discovery."""
    require_owner()
    action = str(parameters.get("action", "list")).lower().strip()
    bridge = get_iot_bridge()

    if action == "list":
        domain = parameters.get("domain")
        devices = bridge.list_devices(domain=domain)
        summary = f"Found {len(devices)} smart device(s)."
        return ToolResult(
            "success",
            summary,
            {"devices": [asdict(d) for d in devices]},
        )

    elif action in {"sync", "discover"}:
        if not bridge.tuya_client.is_configured:
            if bridge.tuya_local_client.configured_ids():
                devices = bridge.sync_local_devices()
                return ToolResult(
                    "success",
                    f"Registered {len(devices)} LAN-configured device(s).",
                    {"devices": [asdict(d) for d in devices], "count": len(devices)},
                    evidence=[{"source": "tuya_local", "synced_count": len(devices)}],
                    side_effect=True,
                )
            return ToolResult(
                "failed",
                "Tuya Cloud is not configured yet. Provide client_id, client_secret, and region via 'configure_tuya' or config/api_keys.json, or configure tuya_local for LAN-only control.",
                {"tuya_configured": False},
            )
        try:
            devices = bridge.sync_tuya_devices()
        except TuyaAPIError as exc:
            return ToolResult("failed", f"Tuya Cloud sync failed: {exc}", {"code": exc.code})
        return ToolResult(
            "success",
            f"Synced {len(devices)} device(s) from Tuya Cloud.",
            {"devices": [asdict(d) for d in devices], "count": len(devices)},
            evidence=[{"source": "tuya_cloud", "synced_count": len(devices)}],
            side_effect=True,
        )

    elif action == "status":
        entity_id = str(parameters.get("entity_id", "")).strip()
        if not entity_id:
            devices = bridge.list_devices(domain=parameters.get("domain"))
            return ToolResult(
                "success",
                f"Found {len(devices)} smart device(s).",
                {"devices": [asdict(d) for d in devices]},
            )
        try:
            dev_data = bridge.refresh_device_status(entity_id)
        except KeyError as exc:
            return ToolResult("failed", str(exc), {})
        except TuyaAPIError as exc:
            return ToolResult("failed", f"Failed to fetch Tuya status: {exc}", {"code": exc.code})
        return ToolResult(
            "success",
            f"Device '{dev_data['name']}' ({dev_data['entity_id']}) is {str(dev_data['state']).upper()}.",
            dev_data,
        )

    elif action == "configure_tuya":
        client_id = str(parameters.get("client_id", "")).strip()
        client_secret = str(parameters.get("client_secret", "")).strip()
        region = str(parameters.get("region", "in")).strip().lower() or "in"
        uid = str(parameters.get("uid", "")).strip()
        base_url = str(parameters.get("base_url", "")).strip()

        if not client_id or not client_secret:
            return ToolResult(
                "failed",
                "Parameters 'client_id' and 'client_secret' are required to configure Tuya Cloud.",
                {},
            )

        cfg = save_tuya_config(
            client_id=client_id,
            client_secret=client_secret,
            region=region,
            uid=uid,
            base_url=base_url,
        )
        bridge.tuya_client.reload_config(cfg)

        synced_devices: list[dict[str, Any]] = []
        sync_error: str | None = None
        if parameters.get("sync", True):
            try:
                synced_devices = [asdict(d) for d in bridge.sync_tuya_devices()]
            except TuyaAPIError as exc:
                sync_error = str(exc)

        summary = f"Saved Tuya Cloud configuration for region '{cfg.region}'."
        if synced_devices:
            summary += f" Synced {len(synced_devices)} device(s)."
        elif sync_error:
            summary += f" Initial sync failed: {sync_error}"

        return ToolResult(
            "success",
            summary,
            {
                "region": cfg.region,
                "base_url": cfg.resolved_base_url,
                "uid": cfg.uid,
                "synced_count": len(synced_devices),
                "devices": synced_devices,
                "sync_error": sync_error,
            },
            side_effect=True,
        )

    elif action in {"turn_on", "turn_off", "toggle", "set"}:
        entity_id = str(parameters.get("entity_id", "")).strip()
        if not entity_id:
            return ToolResult("failed", "Parameter 'entity_id' is required for device control.", {})

        attrs = dict(parameters.get("attributes") or {})
        for key in ("brightness", "temperature", "channel", "dp_code"):
            if key in parameters and parameters[key] is not None:
                attrs[key] = parameters[key]

        service_act = "set_state" if action == "set" else action
        try:
            res = bridge.control_device(entity_id, action=service_act, attributes=attrs)
        except TuyaAPIError as exc:
            return ToolResult("failed", f"Tuya Cloud control failed: {exc}", {"code": exc.code})

        display_name = res.get("name") or res["entity_id"]
        ch_label = res.get("channel_label")
        ch_num = res.get("channel")
        if ch_label and ch_num is not None:
            target_desc = f"{display_name} ({ch_label}, channel {ch_num})"
        elif ch_num is not None:
            target_desc = f"{display_name} (channel {ch_num})"
        else:
            target_desc = f"{display_name} ({res['entity_id']})"
        evidence = [{
            "source": (
                "tuya_local" if res.get("local_dispatched")
                else "tuya_cloud" if res.get("tuya_dispatched")
                else "pending" if res.get("async_pending")
                else "smart_home"
            ),
            "entity_id": res["entity_id"],
            "state": res["state"],
            "channel": ch_num,
            "channel_label": ch_label,
        }]
        if res.get("async_pending"):
            return ToolResult(
                "partial",
                f"{target_desc}: command queued; confirmation pending.",
                res, evidence=evidence, side_effect=True,
            )
        if not res.get("success"):
            error = res.get("error") or "Device control failed."
            return ToolResult("failed", f"{target_desc}: {error}", res,
                              evidence=evidence, side_effect=False)
        if res.get("simulated"):
            summary = f"{target_desc}: simulated state is {res['state'].upper()}."
        else:
            summary = f"{target_desc}: device service accepted the command."
        return ToolResult("success", summary, res, evidence=evidence, side_effect=True)

    elif action == "set_aliases":
        entity_id = str(parameters.get("entity_id", "")).strip()
        aliases = parameters.get("channel_aliases") or parameters.get("attributes") or {}
        if not entity_id or not isinstance(aliases, dict) or not aliases:
            return ToolResult(
                "failed",
                "Parameters 'entity_id' and 'channel_aliases' (e.g. {'1': 'lights', '2': 'fan'}) are required.",
                {},
            )
        try:
            dev = bridge.set_channel_aliases(entity_id, aliases)
        except KeyError as exc:
            return ToolResult("failed", str(exc), {})
        return ToolResult(
            "success",
            f"Updated channel aliases for '{dev.name}' ({dev.entity_id}).",
            asdict(dev),
            side_effect=True,
        )

    elif action == "register":
        entity_id = str(parameters.get("entity_id", "")).strip()
        if not entity_id:
            return ToolResult("failed", "Parameter 'entity_id' is required to register a device.", {})

        name = parameters.get("name")
        domain = parameters.get("domain")
        initial_state = str(parameters.get("state", "off"))
        attributes = parameters.get("attributes") or {}

        dev = bridge.register_device(
            entity_id=entity_id,
            name=name,
            domain=domain,
            initial_state=initial_state,
            attributes=attributes,
        )
        return ToolResult(
            "success",
            f"Registered smart device '{dev.entity_id}' ({dev.name}).",
            asdict(dev),
            side_effect=True,
        )

    return ToolResult(
        "failed",
        (
            f"Unknown action '{action}'. Valid actions are 'list', 'sync', 'status', "
            "'turn_on', 'turn_off', 'toggle', 'set', 'register', 'set_aliases', 'configure_tuya'."
        ),
        {},
    )


TOOL = {
    "name": "smart_home",
    "description": (
        "Control smart home lights, smart switches, plugs, climate, and appliances via Tuya LAN "
        "(low-latency local control) with Tuya Cloud (Smart Life) fallback, Home Assistant, and "
        "local simulated devices. Supports syncing devices, checking live status, turning on/off, "
        "toggling, and setting attributes."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": [
                    "list",
                    "sync",
                    "discover",
                    "status",
                    "turn_on",
                    "turn_off",
                    "toggle",
                    "set",
                    "register",
                    "set_aliases",
                    "configure_tuya",
                ],
                "description": (
                    "Smart home action: 'list' (default), 'sync'/'discover' (pull Smart Life devices "
                    "from Tuya Cloud or register LAN devices), 'status', 'turn_on', 'turn_off', "
                    "'toggle', 'set', 'register', or 'configure_tuya'."
                ),
            },
            "entity_id": {
                "type": "STRING",
                "description": "Device identifier, friendly name (e.g. 'Bedroom Light'), or Tuya device ID.",
            },
            "domain": {
                "type": "STRING",
                "description": "Optional domain filter (e.g., 'light', 'switch', 'climate').",
            },
            "name": {
                "type": "STRING",
                "description": "Human-readable device name for registration.",
            },
            "channel": {
                "type": "INTEGER",
                "description": "Switch gang/channel number (e.g. 1, 2, 3) for multi-gang smart switches.",
            },
            "dp_code": {
                "type": "STRING",
                "description": "Explicit Tuya Data Point code (e.g. 'switch_1', 'switch_led').",
            },
            "brightness": {
                "type": "INTEGER",
                "description": "Brightness percentage (0-100) for dimmable lights.",
            },
            "temperature": {
                "type": "NUMBER",
                "description": "Target temperature in Celsius for climate devices.",
            },
            "attributes": {
                "type": "OBJECT",
                "description": "Additional device attributes or state payload.",
            },
            "channel_aliases": {
                "type": "OBJECT",
                "description": "Map of channel numbers to appliance names (e.g. {'1': 'lights', '2': 'fan'}).",
            },
            "client_id": {
                "type": "STRING",
                "description": "Tuya IoT Platform Access ID / Client ID (for configure_tuya).",
            },
            "client_secret": {
                "type": "STRING",
                "description": "Tuya IoT Platform Access Secret / Client Secret (for configure_tuya).",
            },
            "region": {
                "type": "STRING",
                "description": "Tuya data center region: 'in', 'us', 'eu', 'cn', or 'sg' (for configure_tuya).",
            },
            "uid": {
                "type": "STRING",
                "description": "Optional Tuya App User UID from Linked Tuya App Account (for configure_tuya).",
            },
        },
        "required": ["action"],
    },
    "handler": smart_home,
}

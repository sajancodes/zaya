"""Smart Home IoT Automation Bridge for Zaya.
Created and developed by Sajan Rai.

Provides unified device control across Tuya LAN (low latency), Tuya Cloud
(Smart Life), Home Assistant, and local smart devices (lights, switches,
climate, media players, sensors) with simulated fallback support.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, List, Optional
import urllib.request
import urllib.error

from core.runtime_paths import mutable_path
from core.tuya_cloud import TuyaCloudClient, get_tuya_client
from core.tuya_local import TuyaLocalClient, get_tuya_local_client

logger = logging.getLogger(__name__)

_DEVICES_PATH = mutable_path(Path(__file__).resolve().parent.parent / "memory" / "iot_devices.json")

_TUYA_LIGHT_CATEGORIES = {"dj", "dd", "fwd", "dc", "xdd", "fsd", "tgq", "tgkg"}
_TUYA_SWITCH_DP_PRIORITY = ("switch_led", "switch_1", "switch", "switch_usb1")


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or "device"


@dataclass
class SmartDevice:
    entity_id: str
    name: str
    domain: str  # light, switch, climate, media_player, sensor
    state: str = "off"
    attributes: dict[str, Any] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)


class IoTBridge:
    """Manages smart home entities and dispatches state controls."""

    def __init__(
        self,
        ha_url: Optional[str] = None,
        ha_token: Optional[str] = None,
        storage_path: Optional[Path] = None,
        tuya_client: Optional[TuyaCloudClient] = None,
        tuya_local_client: Optional[TuyaLocalClient] = None,
    ) -> None:
        self.ha_url = (ha_url or "").rstrip("/")
        self.ha_token = ha_token or ""
        self.storage_path = storage_path or _DEVICES_PATH
        self._tuya_client = tuya_client
        self._tuya_local_client = tuya_local_client
        self._lock = threading.RLock()
        self._devices: dict[str, SmartDevice] = {}
        self._load_devices()

    @property
    def tuya_client(self) -> TuyaCloudClient:
        if self._tuya_client is None:
            self._tuya_client = get_tuya_client()
        return self._tuya_client

    @property
    def tuya_local_client(self) -> TuyaLocalClient:
        if self._tuya_local_client is None:
            self._tuya_local_client = get_tuya_local_client()
        return self._tuya_local_client

    def _load_devices(self) -> None:
        with self._lock:
            if self.storage_path.exists():
                try:
                    data = json.loads(self.storage_path.read_text(encoding="utf-8"))
                    for entity_id, raw in data.items():
                        self._devices[entity_id] = SmartDevice(
                            entity_id=entity_id,
                            name=raw.get("name", entity_id),
                            domain=raw.get("domain", entity_id.split(".")[0]),
                            state=raw.get("state", "off"),
                            attributes=raw.get("attributes", {}),
                            updated_at=raw.get("updated_at", time.time()),
                        )
                except Exception as exc:
                    logger.warning("Failed to load IoT devices file: %s", exc)

    def _save_devices(self) -> None:
        with self._lock:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                eid: asdict(dev) for eid, dev in self._devices.items()
            }
            self.storage_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def register_device(
        self,
        entity_id: str,
        name: Optional[str] = None,
        domain: Optional[str] = None,
        initial_state: str = "off",
        attributes: Optional[dict[str, Any]] = None,
    ) -> SmartDevice:
        """Register or update a known smart home device."""
        clean_id = entity_id.strip().lower()
        dom = domain or clean_id.split(".")[0]
        dev_name = name or clean_id.replace("_", " ").title()

        with self._lock:
            dev = SmartDevice(
                entity_id=clean_id,
                name=dev_name,
                domain=dom,
                state=initial_state,
                attributes=attributes or {},
                updated_at=time.time(),
            )
            self._devices[clean_id] = dev
            self._save_devices()
            return dev

    @staticmethod
    def _alias_matches(query: str, alias: str) -> bool:
        """Flexible match between a user query (e.g. 'light', 'wifi') and a channel alias (e.g. 'lights', 'wifi/internet')."""
        q = query.strip().lower()
        a = alias.strip().lower()
        if not q or not a or a in {"nothing", "none", "empty", "unused"}:
            return False
        if q == a:
            return True
        tokens = [t.strip() for t in re.split(r"[/,]+", a) if t.strip()]
        for tok in tokens:
            if q == tok or q.rstrip("s") == tok.rstrip("s"):
                return True
        return q in tokens

    def resolve_target(
        self,
        target: str,
        channel: Optional[int] = None,
    ) -> tuple[Optional[SmartDevice], Optional[int]]:
        """Resolve an identifier (entity_id, Tuya ID, name, or channel alias) to (device, channel)."""
        # Exact identifiers first, but without the fuzzy partial-name fallback:
        # an alias like "fan" must win over a partial device-name match.
        dev = self.get_device(target, allow_partial=False)
        if dev is not None:
            return dev, channel

        clean = target.strip().lower()
        with self._lock:
            for d in self._devices.values():
                aliases = d.attributes.get("channel_aliases") or {}
                if isinstance(aliases, dict):
                    for ch_key, alias_val in aliases.items():
                        if self._alias_matches(clean, str(alias_val)):
                            try:
                                resolved_ch = channel if channel is not None else int(ch_key)
                            except (TypeError, ValueError):
                                resolved_ch = channel
                            return d, resolved_ch

        # Partial device name is a last resort, after explicit channel aliases.
        dev = self.get_device(target)
        if dev is not None:
            return dev, channel
        return None, channel

    def set_channel_aliases(
        self,
        entity_id: str,
        aliases: dict[Any, str],
    ) -> SmartDevice:
        """Persist human-friendly channel labels (e.g. {1: 'lights', 2: 'fan'}) on a device."""
        dev = self.get_device(entity_id)
        if not dev:
            raise KeyError(f"Unknown smart device '{entity_id}'.")
        with self._lock:
            existing = dict(dev.attributes.get("channel_aliases") or {})
            for ch_key, label in aliases.items():
                clean_label = str(label).strip()
                if clean_label:
                    existing[str(ch_key).strip()] = clean_label
            dev.attributes["channel_aliases"] = existing
            dev.updated_at = time.time()
            self._save_devices()
            return dev

    def get_device(
        self,
        entity_id: str,
        allow_partial: bool = True,
    ) -> Optional[SmartDevice]:
        clean = str(entity_id or "").strip().lower()
        with self._lock:
            if clean in self._devices:
                return self._devices[clean]
            for dev in self._devices.values():
                tuya_id = str(dev.attributes.get("tuya_device_id", "")).strip().lower()
                if tuya_id and tuya_id == clean:
                    return dev
            for dev in self._devices.values():
                if dev.name.strip().lower() == clean:
                    return dev
            # Unambiguous partial name match (e.g. "bedroom" -> "Bedroom Light")
            if allow_partial:
                matches = [d for d in self._devices.values() if clean in d.name.strip().lower()]
                if len(matches) == 1:
                    return matches[0]
            return None

    def list_devices(self, domain: Optional[str] = None) -> List[SmartDevice]:
        with self._lock:
            if domain:
                clean_dom = domain.strip().lower()
                return [d for d in self._devices.values() if d.domain == clean_dom]
            return list(self._devices.values())

    @staticmethod
    def _extract_tuya_dps(status_list: Any) -> tuple[dict[str, Any], str, str]:
        """Parse Tuya status list into (dp_map, primary_switch_code, state_str)."""
        dp_map: dict[str, Any] = {}
        if isinstance(status_list, list):
            for item in status_list:
                if isinstance(item, dict) and "code" in item:
                    dp_map[str(item["code"])] = item.get("value")

        primary_dp = ""
        for candidate in _TUYA_SWITCH_DP_PRIORITY:
            if candidate in dp_map:
                primary_dp = candidate
                break
        if not primary_dp:
            for code in dp_map:
                if code.startswith("switch"):
                    primary_dp = code
                    break
        # Do not invent "switch_1" when the device reports no controllable DP.

        raw_val = dp_map.get(primary_dp) if primary_dp else None
        if isinstance(raw_val, str):
            state = "on" if raw_val.strip().lower() in {"1", "true", "on"} else "off"
        elif isinstance(raw_val, (bool, int, float)):
            state = "on" if raw_val else "off"
        else:
            state = "off"
        return dp_map, primary_dp, state

    def sync_tuya_devices(self) -> List[SmartDevice]:
        """Discover and sync Smart Life / Tuya devices from Tuya Cloud."""
        raw_devices = self.tuya_client.list_devices()
        synced: list[SmartDevice] = []
        with self._lock:
            for raw in raw_devices:
                if not isinstance(raw, dict):
                    continue
                tuya_id = str(raw.get("id") or "").strip()
                if not tuya_id:
                    continue
                name = str(raw.get("customName") or raw.get("name") or tuya_id).strip()
                category = str(raw.get("category") or "").strip().lower()
                domain = "light" if category in _TUYA_LIGHT_CATEGORIES else "switch"
                online = bool(raw.get("online", raw.get("isOnline", True)))

                status_list = raw.get("status")
                if not isinstance(status_list, list):
                    try:
                        status_list = self.tuya_client.get_device_status(tuya_id)
                    except Exception as exc:
                        logger.debug("Could not fetch status for Tuya device %s: %s", tuya_id, exc)
                        status_list = []

                dp_map, primary_dp, state = self._extract_tuya_dps(status_list)

                # Reuse existing entity_id if already synced by tuya_device_id
                existing = self.get_device(tuya_id)
                if existing is not None:
                    entity_id = existing.entity_id
                else:
                    base_id = f"{domain}.{_slugify(name)}"
                    entity_id = base_id
                    if entity_id in self._devices and self._devices[entity_id].attributes.get("tuya_device_id") != tuya_id:
                        entity_id = f"{base_id}_{tuya_id[-4:].lower()}"

                attrs = {
                    "provider": "tuya",
                    "tuya_device_id": tuya_id,
                    "tuya_category": category,
                    "tuya_dp_code": primary_dp,
                    "tuya_dps": dp_map,
                    "online": online,
                    "local_available": self.tuya_local_client.is_configured(tuya_id),
                }
                if existing is not None and existing.attributes.get("channel_aliases"):
                    attrs["channel_aliases"] = existing.attributes["channel_aliases"]
                dev = SmartDevice(
                    entity_id=entity_id,
                    name=name,
                    domain=domain,
                    state=state,
                    attributes=attrs,
                    updated_at=time.time(),
                )
                self._devices[entity_id] = dev
                synced.append(dev)

            self._save_devices()
        return synced

    def sync_local_devices(self) -> List[SmartDevice]:
        """Register LAN-configured devices so they work even without cloud sync."""
        synced: list[SmartDevice] = []
        with self._lock:
            for tuya_id in sorted(self.tuya_local_client.configured_ids()):
                cfg = self.tuya_local_client.get_config(tuya_id)
                name = (cfg.name if cfg else "") or tuya_id
                domain = (
                    "light"
                    if cfg and any("bright" in str(code).lower() for code in (cfg.dp_codes or {}).values())
                    else "switch"
                )
                base_id = f"{domain}.{_slugify(name)}"
                existing = self.get_device(tuya_id)
                entity_id = existing.entity_id if existing else base_id
                if entity_id in self._devices and self._devices[entity_id].attributes.get("tuya_device_id") != tuya_id:
                    entity_id = f"{base_id}_{tuya_id[-4:].lower()}"
                status_list = self.tuya_local_client.get_status(tuya_id)
                if status_list:
                    dp_map, primary_dp, state = self._extract_tuya_dps(status_list)
                    attrs = {
                        "provider": "tuya_local",
                        "tuya_device_id": tuya_id,
                        "tuya_dp_code": primary_dp,
                        "tuya_dps": dp_map,
                        "local_available": True,
                        "online": True,
                    }
                elif existing is not None:
                    # LAN is unreachable. Merge into the known device instead of
                    # replacing it with off/{}/switch_1: keep provider, DP code,
                    # DP map and state, and only mark it offline.
                    attrs = dict(existing.attributes)
                    attrs["tuya_device_id"] = tuya_id
                    attrs["local_available"] = True
                    attrs["online"] = False
                    dp_map = dict(attrs.get("tuya_dps") or {})
                    primary_dp = str(attrs.get("tuya_dp_code") or "")
                    state = existing.state
                else:
                    # No cached device and no LAN status: register it offline
                    # without inventing a primary DP code.
                    dp_map, primary_dp, state = {}, "", "off"
                    attrs = {
                        "provider": "tuya_local",
                        "tuya_device_id": tuya_id,
                        "tuya_dp_code": "",
                        "tuya_dps": {},
                        "local_available": True,
                        "online": False,
                    }
                if existing is not None and existing.attributes.get("channel_aliases"):
                    attrs["channel_aliases"] = existing.attributes["channel_aliases"]
                dev = SmartDevice(
                    entity_id=entity_id,
                    name=name,
                    domain=domain,
                    state=state,
                    attributes=attrs,
                    updated_at=time.time(),
                )
                self._devices[entity_id] = dev
                synced.append(dev)
            if synced:
                self._save_devices()
        return synced

    def refresh_device_status(self, entity_id: str) -> dict[str, Any]:
        """Refresh live state over LAN first, then Tuya Cloud, else cached state."""
        dev = self.get_device(entity_id)
        if not dev:
            raise KeyError(f"Unknown smart device '{entity_id}'.")

        tuya_id = str(dev.attributes.get("tuya_device_id") or "").strip()
        if tuya_id and self.tuya_local_client.is_configured(tuya_id):
            status_list = self.tuya_local_client.get_status(tuya_id)
            if status_list:
                dp_map, primary_dp, state = self._extract_tuya_dps(status_list)
                with self._lock:
                    dev.state = state
                    dev.attributes["tuya_dp_code"] = primary_dp
                    dev.attributes["tuya_dps"] = dp_map
                    dev.attributes["local_available"] = True
                    dev.updated_at = time.time()
                    self._save_devices()
                return asdict(dev)

        if tuya_id and self.tuya_client.is_configured:
            status_list = self.tuya_client.get_device_status(tuya_id)
            with self._lock:
                if status_list:
                    dp_map, primary_dp, state = self._extract_tuya_dps(status_list)
                    dev.state = state
                    dev.attributes["tuya_dp_code"] = primary_dp
                    dev.attributes["tuya_dps"] = dp_map
                else:
                    # No DPs returned: retain cached state/DPS, only mark offline.
                    dev.attributes["online"] = False
                dev.updated_at = time.time()
                self._save_devices()

        return asdict(dev)

    @staticmethod
    def _primary_dp_code(dev: SmartDevice, attrs: dict[str, Any]) -> str:
        """Resolve the Data Point code for the requested switch/channel."""
        dp_code = str(attrs.get("dp_code") or "").strip()
        channel = attrs.get("channel")
        tuya_dps = dev.attributes.get("tuya_dps") or {}
        if not dp_code and channel is not None:
            try:
                channel_no = int(channel)
            except (TypeError, ValueError):
                channel_no = None
            if channel_no is not None:
                # Resolve through the device's real DP namespace. Never invent
                # switch_N for a single-DP device: a bare "switch 1" must map
                # to the code the device actually exposes.
                candidate = f"switch_{channel_no}"
                if candidate in tuya_dps:
                    dp_code = candidate
                else:
                    suffix_re = re.compile(r"(\d+)$")
                    for code in tuya_dps:
                        match = suffix_re.search(str(code))
                        if match and int(match.group(1)) == channel_no:
                            dp_code = str(code)
                            break
        if not dp_code:
            dp_code = str(dev.attributes.get("tuya_dp_code") or "").strip()
        return dp_code

    @staticmethod
    def _brightness_command(dev: SmartDevice, attrs: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Build the dimmer command using the device's known Data Points."""
        if attrs.get("brightness") is None:
            return None
        try:
            pct = max(0, min(100, int(attrs["brightness"])))
        except (TypeError, ValueError):
            return None
        tuya_dps = dev.attributes.get("tuya_dps") or {}
        if "bright_value_v2" in tuya_dps:
            return {"code": "bright_value_v2", "value": max(10, min(1000, pct * 10))}
        if "bright_value" in tuya_dps:
            return {"code": "bright_value", "value": max(25, min(255, int(pct * 2.55)))}
        return None

    def _tuya_commands(
        self,
        dev: SmartDevice,
        new_state: str,
        attrs: dict[str, Any],
    ) -> list[dict[str, Any]]:
        commands: list[dict[str, Any]] = [
            {"code": self._primary_dp_code(dev, attrs), "value": new_state == "on"}
        ]
        brightness = self._brightness_command(dev, attrs)
        if brightness is not None:
            commands.append(brightness)
        return commands

    def _dispatch_tuya_control(
        self,
        dev: SmartDevice,
        new_state: str,
        attrs: dict[str, Any],
    ) -> bool:
        """Send control commands to Tuya Cloud for a Tuya-backed device."""
        tuya_id = str(dev.attributes.get("tuya_device_id") or "").strip()
        if not tuya_id or not self.tuya_client.is_configured:
            return False
        return self.tuya_client.send_commands(tuya_id, self._tuya_commands(dev, new_state, attrs))

    def _dispatch_tuya_local_control(
        self,
        dev: SmartDevice,
        new_state: str,
        attrs: dict[str, Any],
    ) -> bool:
        """Send control commands over the LAN; False means use cloud fallback."""
        tuya_id = str(dev.attributes.get("tuya_device_id") or "").strip()
        if not tuya_id or not self.tuya_local_client.is_configured(tuya_id):
            return False
        try:
            return self.tuya_local_client.send_commands(
                tuya_id,
                self._tuya_commands(dev, new_state, attrs),
                dp_map=dev.attributes.get("tuya_dps") or {},
            )
        except Exception as exc:
            logger.warning("Tuya LAN control failed for %s: %s", tuya_id, exc)
            return False

    @staticmethod
    def _failed_control_result(
        entity_id: str,
        action: str,
        error: str,
        *,
        channel: Optional[int] = None,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        """Build an explicit failure result; never imply an on/success state."""
        return {
            "entity_id": entity_id,
            "name": entity_id,
            "action": action,
            "state": "unknown",
            "channel": channel,
            "channel_label": "",
            "attributes": {},
            "local_dispatched": False,
            "tuya_dispatched": False,
            "ha_dispatched": False,
            "async_dispatched": async_dispatch,
            "async_pending": False,
            "success": False,
            "error": error,
            "updated_at": time.time(),
        }

    def control_device(
        self,
        entity_id: str,
        action: str,  # turn_on, turn_off, toggle, set_state
        attributes: Optional[dict[str, Any]] = None,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        """Dispatch control command to Tuya Cloud, Home Assistant, or simulated local state."""
        attrs = dict(attributes or {})
        if "async_dispatch" in attrs:
            async_dispatch = bool(attrs.pop("async_dispatch"))
        clean_id = str(entity_id or "").strip().lower()
        raw_channel = attrs.get("channel")
        try:
            explicit_channel = int(raw_channel) if raw_channel is not None else None
        except (TypeError, ValueError):
            logger.warning("Invalid channel %r for '%s'; refusing control.", raw_channel, clean_id)
            return self._failed_control_result(
                clean_id, action, "invalid_channel", async_dispatch=async_dispatch
            )

        dev, resolved_channel = self.resolve_target(entity_id, channel=explicit_channel)
        if not dev:
            # No implicit registration: only an explicit register creates devices.
            logger.warning("Unknown smart device '%s'; refusing control.", clean_id)
            return self._failed_control_result(
                clean_id, action, "unknown_device", async_dispatch=async_dispatch
            )
        clean_id = dev.entity_id

        if resolved_channel is not None:
            attrs["channel"] = resolved_channel

        # Resolve the exact DP that will be sent; use it for both toggle and the
        # optimistic in-memory update instead of assuming a switch_N key.
        resolved_dp_code = self._primary_dp_code(dev, attrs)

        channel_label = ""
        if resolved_channel is not None:
            aliases = dev.attributes.get("channel_aliases") or {}
            if isinstance(aliases, dict):
                channel_label = str(aliases.get(str(resolved_channel)) or "").strip()

        new_state = dev.state
        if action == "turn_on":
            new_state = "on"
        elif action == "turn_off":
            new_state = "off"
        elif action == "toggle":
            dps = dev.attributes.get("tuya_dps") or {}
            raw = dps.get(resolved_dp_code) if resolved_dp_code else None
            if raw is None:
                new_state = "off" if dev.state == "on" else "on"
            elif isinstance(raw, str):
                current_on = raw.strip().lower() in {"1", "true", "on"}
                new_state = "off" if current_on else "on"
            elif isinstance(raw, (bool, int, float)):
                new_state = "off" if raw else "on"
            else:
                new_state = "off" if dev.state == "on" else "on"
        elif action == "set_state":
            raw_state = attrs.pop("state", None)
            clean_state = str(raw_state or "").strip().lower()
            if clean_state not in {"on", "off"}:
                logger.warning("Invalid state %r for '%s'; refusing control.", raw_state, clean_id)
                return self._failed_control_result(
                    clean_id, action, "invalid_state",
                    channel=resolved_channel, async_dispatch=async_dispatch,
                )
            new_state = clean_state

        # Shared result reconciled by the background thread when available.
        async_result: dict[str, Any] = {"done": False, "local": False, "tuya": False, "ha": False}

        requested_at = time.time()
        tuya_id = str(dev.attributes.get("tuya_device_id") or "").strip()
        has_home_assistant = bool(self.ha_url and self.ha_token)
        simulated = not tuya_id and not has_home_assistant

        def _dispatch_network_and_save() -> tuple[bool, bool, bool]:
            local_ok = False
            tuya_ok = False
            ha_ok = False
            if tuya_id:
                local_ok = self._dispatch_tuya_local_control(dev, new_state, dict(attrs))
                if not local_ok and self.tuya_client.is_configured:
                    try:
                        tuya_ok = self._dispatch_tuya_control(dev, new_state, dict(attrs))
                    except Exception as exc:
                        logger.warning("Tuya cloud control failed for %s: %s", clean_id, exc)
            if has_home_assistant:
                ha_ok = self._forward_ha_service(dev.domain, action, clean_id, dict(attrs))
            if simulated or local_ok or tuya_ok or ha_ok:
                with self._lock:
                    if self._devices.get(clean_id) is dev and dev.updated_at <= requested_at:
                        tuya_dps = dev.attributes.get("tuya_dps")
                        if resolved_dp_code and isinstance(tuya_dps, dict):
                            tuya_dps[resolved_dp_code] = (new_state == "on")
                        dev.state = new_state
                        dev.attributes.update({key: value for key, value in attrs.items() if key not in {"channel", "dp_code"}})
                        dev.updated_at = requested_at
                        try:
                            self._save_devices()
                        except OSError as exc:
                            logger.warning("Could not persist IoT device state for %s: %s", clean_id, exc)
            async_result.update(done=True, local=local_ok, tuya=tuya_ok, ha=ha_ok)
            return local_ok, tuya_ok, ha_ok

        local_success = False
        tuya_success = False
        ha_success = False
        if async_dispatch and not simulated:
            threading.Thread(
                target=_dispatch_network_and_save,
                daemon=True,
                name="IoTAsyncDispatch",
            ).start()
            # Configuration only identifies a *possible* path, never a completed
            # dispatch. Report pending/unverified until the thread reconciles a
            # real result into the shared holder.
            if async_result.get("done"):
                local_success = bool(async_result["local"])
                tuya_success = bool(async_result["tuya"])
                ha_success = bool(async_result["ha"])
        else:
            local_success, tuya_success, ha_success = _dispatch_network_and_save()

        return {
            "entity_id": clean_id,
            "name": dev.name,
            "action": action,
            "state": dev.state,
            "channel": resolved_channel,
            "channel_label": channel_label,
            "attributes": dev.attributes,
            "local_dispatched": local_success,
            "tuya_dispatched": tuya_success,
            "ha_dispatched": ha_success,
            "async_dispatched": async_dispatch,
            "async_pending": async_dispatch and not async_result.get("done"),
            "success": simulated or local_success or tuya_success or ha_success,
            "simulated": simulated,
            "requested_state": new_state,
            "updated_at": dev.updated_at,
        }

    def _forward_ha_service(
        self,
        domain: str,
        service: str,
        entity_id: str,
        service_data: dict[str, Any],
    ) -> bool:
        """Call Home Assistant REST API service endpoint."""
        url = f"{self.ha_url}/api/services/{domain}/{service}"
        payload = {"entity_id": entity_id, **service_data}
        data_bytes = json.dumps(payload).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=data_bytes,
            headers={
                "Authorization": f"Bearer {self.ha_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return resp.status in (200, 201)
        except Exception as exc:
            logger.warning("Failed to reach Home Assistant at %s: %s", url, exc)
            return False


_bridge: Optional[IoTBridge] = None
_bridge_lock = threading.Lock()


def get_iot_bridge() -> IoTBridge:
    global _bridge
    created = False
    with _bridge_lock:
        if _bridge is None:
            ha_url = ha_token = ""
            try:
                from core.home_assistant import load_config as _load_ha_config
                _ha = _load_ha_config()
                ha_url, ha_token = _ha["base_url"], _ha["token"]
            except Exception:
                pass
            _bridge = IoTBridge(ha_url=ha_url or None, ha_token=ha_token or None)
            created = True
        bridge = _bridge

    if created:
        # Publish the singleton first, then do the slow lazy work outside the
        # lock: LAN sync can block and must not delay the first utterance or
        # contend with concurrent callers.
        try:
            bridge.sync_local_devices()
        except Exception as exc:
            logger.warning("Failed to register LAN devices at startup: %s", exc)
        try:
            if bridge.tuya_client.is_configured:
                threading.Thread(
                    target=bridge.tuya_client.warm_up,
                    daemon=True,
                    name="TuyaWarmUp",
                ).start()
        except Exception as exc:
            logger.warning("Failed to warm up Tuya cloud client: %s", exc)
    return bridge

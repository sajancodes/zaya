"""Tuya Local (LAN) protocol client for Zaya.
Created and developed by Sajan Rai.

Zero-cloud fallback for Smart Life / Tuya devices on the same subnet. Uses the
installed ``tinytuya`` package only at the point of use, keeps one persistent
session per device, and never logs or exposes the device local key.

Configuration lives in the gitignored ``config/api_keys.json`` under a
``tuya_local`` block keyed by Tuya device ID::

    "tuya_local": {
        "<device_id>": {
            "local_key": "...",
            "address": "192.168.1.50",
            "version": 3.3,
            "name": "Wi-Fi 4CH Switch",
            "dp_codes": {"1": "switch_1", "2": "switch_2"}
        }
    }

A single device can also be configured with TUYA_LOCAL_DEVICE_ID,
TUYA_LOCAL_KEY, TUYA_LOCAL_ADDRESS and TUYA_LOCAL_VERSION environment variables.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

from core.runtime_paths import mutable_path

logger = logging.getLogger(__name__)

_CONFIG_PATH = mutable_path(Path(__file__).resolve().parents[1] / "config" / "api_keys.json")
_BROADCAST_ADDRESS = "255.255.255.255"
_SWITCH_INDEX_RE = re.compile(r"^switch_(\d+)$", re.IGNORECASE)


class TuyaLocalError(RuntimeError):
    """Raised when local Tuya control is unavailable or misconfigured."""


@dataclass(frozen=True)
class TuyaLocalDeviceConfig:
    """LAN credentials and Data Point map for one Tuya device."""

    device_id: str
    local_key: str = ""
    address: str = ""
    version: float = 3.3
    name: str = ""
    dp_codes: dict[str, str] = field(default_factory=dict)

    @property
    def is_configured(self) -> bool:
        return bool(self.device_id.strip() and self.local_key.strip())

    def __repr__(self) -> str:
        return (
            f"TuyaLocalDeviceConfig(device_id={self.device_id!r}, "
            f"address={self.address!r}, version={self.version!r}, local_key='***')"
        )

    __str__ = __repr__


def _entry_to_config(device_id: str, entry: dict[str, Any]) -> TuyaLocalDeviceConfig:
    raw_version = entry.get("version", 3.3)
    try:
        version = float(raw_version)
    except (TypeError, ValueError):
        version = 3.3
    raw_dp = entry.get("dp_codes") or {}
    dp_codes = {str(k): str(v) for k, v in raw_dp.items()} if isinstance(raw_dp, dict) else {}
    return TuyaLocalDeviceConfig(
        device_id=str(entry.get("device_id") or entry.get("id") or device_id).strip(),
        local_key=str(entry.get("local_key") or entry.get("key") or "").strip(),
        address=str(entry.get("address") or entry.get("ip") or "").strip(),
        version=version,
        name=str(entry.get("name") or "").strip(),
        dp_codes=dp_codes,
    )


def load_tuya_local_config(
    config_path: Optional[Path] = None,
    data: Optional[dict[str, Any]] = None,
) -> dict[str, TuyaLocalDeviceConfig]:
    """Load LAN device entries from api_keys.json (or supplied data) plus env overrides."""
    if data is None:
        path = config_path or _CONFIG_PATH
        data = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception as exc:
                logger.warning("Failed to read Tuya LAN config from %s: %s", path, exc)

    block = data.get("tuya_local") if isinstance(data, dict) else None
    entries: dict[str, TuyaLocalDeviceConfig] = {}
    if isinstance(block, dict):
        for key, raw in block.items():
            if isinstance(raw, dict):
                cfg = _entry_to_config(key, raw)
                if cfg.device_id:
                    # Lookups are case-insensitive; store keys the same way.
                    entries[cfg.device_id.strip().lower()] = cfg
    elif isinstance(block, list):
        for raw in block:
            if isinstance(raw, dict):
                cfg = _entry_to_config(str(raw.get("id") or raw.get("device_id") or ""), raw)
                if cfg.device_id:
                    entries[cfg.device_id.strip().lower()] = cfg

    env_id = os.environ.get("TUYA_LOCAL_DEVICE_ID", "").strip()
    env_key = os.environ.get("TUYA_LOCAL_KEY", "").strip()
    if env_id and env_key:
        env_dp: dict[str, str] = {}
        raw_dp = os.environ.get("TUYA_LOCAL_DP_CODES", "").strip()
        if raw_dp:
            try:
                parsed = json.loads(raw_dp)
                if isinstance(parsed, dict):
                    env_dp = {str(k): str(v) for k, v in parsed.items()}
            except Exception:
                logger.debug("Ignoring malformed TUYA_LOCAL_DP_CODES")
        entries[env_id.strip().lower()] = TuyaLocalDeviceConfig(
            device_id=env_id,
            local_key=env_key,
            address=os.environ.get("TUYA_LOCAL_ADDRESS", "").strip(),
            version=float(os.environ.get("TUYA_LOCAL_VERSION", "3.3") or 3.3),
            dp_codes=env_dp,
        )
    return entries


def save_tuya_local_config(
    entries: dict[str, Any],
    config_path: Optional[Path] = None,
) -> dict[str, TuyaLocalDeviceConfig]:
    """Persist LAN entries into api_keys.json without disturbing other keys."""
    path = config_path or _CONFIG_PATH
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:
            logger.warning("Could not parse existing %s while saving Tuya LAN config: %s", path, exc)

    block = data.get("tuya_local") if isinstance(data.get("tuya_local"), dict) else {}
    for device_id, raw in entries.items():
        if isinstance(raw, TuyaLocalDeviceConfig):
            raw = {
                "local_key": raw.local_key,
                "address": raw.address,
                "version": raw.version,
                "name": raw.name,
                "dp_codes": raw.dp_codes,
            }
        if isinstance(raw, dict):
            block[str(device_id)] = dict(raw)
    data["tuya_local"] = block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return load_tuya_local_config(config_path=path)


def import_from_tinytuya_json(path: Path) -> dict[str, dict[str, Any]]:
    """Convert ``tinytuya wizard`` output into api_keys.json LAN entries."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    devices = raw.get("devices") if isinstance(raw, dict) else raw
    if not isinstance(devices, list):
        return {}
    entries: dict[str, dict[str, Any]] = {}
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        device_id = str(dev.get("id") or dev.get("device_id") or "").strip()
        if not device_id:
            continue
        entry: dict[str, Any] = {
            "local_key": str(dev.get("key") or dev.get("local_key") or "").strip(),
            "address": str(dev.get("ip") or dev.get("last_ip") or dev.get("address") or "").strip(),
            "version": dev.get("version", 3.3),
            "name": str(dev.get("name") or "").strip(),
        }
        # tinytuya wizard saves the cloud DP mapping as
        # {"1": {"code": "switch_1", ...}, "2": {"code": "bright_value_v2", ...}}
        mapping = dev.get("mapping")
        if isinstance(mapping, dict):
            dp_codes = {
                str(index): str(info["code"])
                for index, info in mapping.items()
                if isinstance(info, dict) and info.get("code")
            }
            if dp_codes:
                entry["dp_codes"] = dp_codes
        entries[device_id] = entry
    return entries


def dp_code_to_index(
    code: str,
    cfg: TuyaLocalDeviceConfig,
    dp_map: Optional[dict[str, Any]] = None,
) -> Optional[int]:
    """Map a Tuya Data Point code to its numeric index for tinytuya.

    ``cfg.dp_codes`` maps index -> code. The live ``dp_map`` is also consulted
    (as a reverse lookup) so codes discovered at runtime resolve to the right
    index even when they are absent from the static config.
    """
    clean = str(code or "").strip()
    if not clean:
        return None
    lower = clean.lower()

    # Static configuration: index -> code.
    for index, mapped_code in (cfg.dp_codes or {}).items():
        if str(mapped_code).strip().lower() == lower:
            try:
                return int(index)
            except (TypeError, ValueError):
                continue

    # Live DP map: reverse lookup. Accept code -> index, index -> code, and
    # nested {"code": ..., "index": ...} shapes.
    if isinstance(dp_map, dict):
        for key, value in dp_map.items():
            key_str = str(key).strip()
            if key_str.lower() == lower:
                candidate = value.get("index") if isinstance(value, dict) else value
                # bool is an int subclass; a DP value of True/False is not an index.
                if not isinstance(candidate, bool):
                    try:
                        return int(candidate)
                    except (TypeError, ValueError):
                        pass
            mapped = value.get("code") if isinstance(value, dict) else value
            if isinstance(mapped, str) and mapped.strip().lower() == lower:
                try:
                    return int(key_str)
                except (TypeError, ValueError):
                    continue

    # Numeric codes and conventional switch names.
    if clean.isdigit():
        return int(clean)
    match = _SWITCH_INDEX_RE.match(clean)
    if match:
        return int(match.group(1))
    if lower == "switch_led":
        return 1
    return None


def dp_index_to_code(index: Any, cfg: TuyaLocalDeviceConfig) -> str:
    """Map a numeric DP index back to a human-readable code."""
    codes = cfg.dp_codes or {}
    key = str(index)
    if key in codes:
        return codes[key]
    try:
        numeric = str(int(index))
    except (TypeError, ValueError):
        numeric = ""
    if numeric and numeric in codes:
        return codes[numeric]
    return f"switch_{index}"


class TuyaLocalClient:
    """Thread-safe LAN controller with one persistent session per device."""

    def __init__(
        self,
        configs: Optional[dict[str, TuyaLocalDeviceConfig]] = None,
        config_path: Optional[Path] = None,
        tinytuya_module: Any = None,
    ) -> None:
        self._configs = configs if configs is not None else load_tuya_local_config(config_path)
        self._module = tinytuya_module
        self._lock = threading.RLock()
        self._devices: dict[str, Any] = {}

    def configured_ids(self) -> set[str]:
        return {dev_id for dev_id, cfg in self._configs.items() if cfg.is_configured}

    def is_configured(self, device_id: str) -> bool:
        cfg = self._configs.get(str(device_id or "").strip().lower())
        return bool(cfg and cfg.is_configured)

    def get_config(self, device_id: str) -> Optional[TuyaLocalDeviceConfig]:
        return self._configs.get(str(device_id or "").strip().lower())

    def set_dp_codes(self, device_id: str, dp_codes: dict[str, str]) -> None:
        """Attach discovered DP code names to a configured device (in-memory)."""
        clean_id = str(device_id or "").strip().lower()
        cfg = self._configs.get(clean_id)
        if cfg is None:
            return
        merged = dict(cfg.dp_codes)
        merged.update({str(k): str(v) for k, v in dp_codes.items()})
        with self._lock:
            self._configs[clean_id] = replace(cfg, dp_codes=merged)

    def _get_module(self) -> Any:
        if self._module is None:
            try:
                import tinytuya  # type: ignore
            except ImportError as exc:  # pragma: no cover - depends on install
                raise TuyaLocalError("tinytuya is not installed; run pip install tinytuya.") from exc
            self._module = tinytuya
        return self._module

    def _device(self, device_id: str) -> Any:
        clean_id = str(device_id or "").strip().lower()
        with self._lock:
            if clean_id in self._devices:
                return self._devices[clean_id]
            cfg = self._configs.get(clean_id)
            if cfg is None or not cfg.is_configured:
                raise TuyaLocalError(f"No LAN configuration for device '{device_id}'.")
            dev = self._get_module().Device(
                cfg.device_id,
                cfg.address or _BROADCAST_ADDRESS,
                cfg.local_key,
                version=cfg.version,
            )
            setter = getattr(dev, "set_socketPersistent", None)
            if callable(setter):
                try:
                    setter(True)
                except Exception:  # pragma: no cover - version dependent
                    logger.debug("tinytuya persistent socket not available for %s", clean_id)
            self._devices[clean_id] = dev
            return dev

    def _invalidate(self, device_id: str) -> None:
        clean_id = str(device_id or "").strip().lower()
        with self._lock:
            dev = self._devices.pop(clean_id, None)
        if dev is not None:
            closer = getattr(dev, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass

    def get_status(self, device_id: str) -> list[dict[str, Any]]:
        """Return LAN status in the same shape as Tuya Cloud status lists."""
        if not self.is_configured(device_id):
            return []
        try:
            dev = self._device(device_id)
            raw = dev.status()
            dps = raw.get("dps") if isinstance(raw, dict) else None
            if not isinstance(dps, dict):
                # A malformed reply often means a stale/broken persistent socket.
                self._invalidate(device_id)
                return []
            cfg = self.get_config(device_id)
            if cfg is None:
                return []
            return [
                {"code": dp_index_to_code(index, cfg), "value": value}
                for index, value in dps.items()
            ]
        except Exception as exc:
            logger.debug("Tuya LAN status failed for %s: %s", device_id, exc)
            self._invalidate(device_id)
            return []

    def send_commands(
        self,
        device_id: str,
        commands: list[dict[str, Any]],
        dp_map: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Send Data Point commands over LAN; False means fall back to cloud."""
        if not self.is_configured(device_id):
            return False
        cfg = self.get_config(device_id)
        if cfg is None:
            return False
        # Validate every command before sending anything: a partial LAN success
        # must never be reported (the caller would skip its cloud fallback).
        mapped: list[tuple[int, Any]] = []
        for command in commands:
            if not isinstance(command, dict):
                logger.debug("Malformed LAN command for %s: %r", device_id, command)
                return False
            index = dp_code_to_index(command.get("code", ""), cfg, dp_map)
            if index is None:
                logger.debug("No LAN DP index for code '%s' on %s", command.get("code"), device_id)
                return False
            mapped.append((index, command.get("value")))

        for index, value in mapped:
            try:
                dev = self._device(device_id)
                dev.set_value(index, value)
            except Exception as exc:
                logger.debug("Tuya LAN command failed for %s: %s", device_id, exc)
                self._invalidate(device_id)
                return False
        return bool(mapped)


_local_client: Optional[TuyaLocalClient] = None
_local_lock = threading.Lock()


def get_tuya_local_client() -> TuyaLocalClient:
    """Return the singleton TuyaLocalClient instance."""
    global _local_client
    with _local_lock:
        if _local_client is None:
            _local_client = TuyaLocalClient()
        return _local_client

"""Home Assistant REST client for Zaya.

Configuration (first match wins): ZAYA_HA_URL / ZAYA_HA_TOKEN environment
variables, else config/home_assistant.json with {"base_url": ..., "token": ...}
(stored via the locked config writer so secrets are never half-written).

Safety: service calls are allowlisted to ordinary device domains. Arbitrary
script/automation/shell services are refused — a voice-driven assistant must
not be able to run arbitrary HA scripts. The token is never logged.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib import error as urlerror
from urllib import request as urlrequest

from core.runtime_paths import mutable_path

_CONFIG_PATH = mutable_path(Path(__file__).resolve().parent.parent / "config" / "home_assistant.json")

_ALLOWED_DOMAINS = {
    "light", "switch", "cover", "climate", "fan", "media_player",
    "lock", "siren", "input_boolean", "vacuum", "humidifier",
}
_ALLOWED_SERVICES = {
    "turn_on", "turn_off", "toggle", "open_cover", "close_cover", "stop_cover",
    "set_temperature", "set_hvac_mode", "set_fan_mode", "lock", "unlock",
    "play_media", "media_play", "media_pause", "media_stop",
    "volume_set", "volume_mute", "volume_up", "volume_down",
    "start", "stop", "pause", "set_preset_mode", "set_percentage",
}


def load_config() -> Dict[str, str]:
    """Return {'base_url': ..., 'token': ...} (either may be empty)."""
    url = os.environ.get("ZAYA_HA_URL", "").strip()
    token = os.environ.get("ZAYA_HA_TOKEN", "").strip()
    if url and token:
        return {"base_url": url.rstrip("/"), "token": token}
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "base_url": (url or str(data.get("base_url") or "")).strip().rstrip("/"),
        "token": token or str(data.get("token") or "").strip(),
    }


class HomeAssistantClient:
    """Minimal, fail-closed HA REST client."""

    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 5.0):
        cfg = load_config() if base_url is None and token is None else {
            "base_url": (base_url or "").rstrip("/"), "token": token or ""}
        self.base_url = cfg["base_url"]
        self._token = cfg["token"]
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self._token)

    def _request(self, method: str, path: str, payload: dict | None = None) -> Any:
        if not self.configured:
            raise RuntimeError("Home Assistant is not configured (set ZAYA_HA_URL/ZAYA_HA_TOKEN or config/home_assistant.json).")
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urlrequest.Request(
            f"{self.base_url}{path}", data=body, method=method,
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        try:
            with urlrequest.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else None
        except urlerror.HTTPError as e:
            raise RuntimeError(f"Home Assistant HTTP {e.code} on {path}") from None
        except (urlerror.URLError, TimeoutError, OSError) as e:
            raise RuntimeError(f"Home Assistant unreachable at {self.base_url}") from None

    def ping(self) -> bool:
        try:
            return self._request("GET", "/api/") is not None
        except Exception:
            return False

    def states(self, domain: str | None = None) -> List[Dict[str, Any]]:
        data = self._request("GET", "/api/states")
        items = data if isinstance(data, list) else []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            entity_id = str(item.get("entity_id") or "")
            if domain and not entity_id.startswith(domain.strip().lower() + "."):
                continue
            attrs = item.get("attributes") or {}
            out.append({
                "entity_id": entity_id,
                "state": item.get("state"),
                "name": attrs.get("friendly_name") or entity_id,
            })
        return out

    def get_state(self, entity_id: str) -> Dict[str, Any] | None:
        try:
            data = self._request("GET", f"/api/states/{entity_id.strip()}")
        except RuntimeError:
            return None
        return data if isinstance(data, dict) else None

    def call_service(self, domain: str, service: str, entity_id: str,
                     data: dict | None = None) -> Dict[str, Any]:
        domain = domain.strip().lower()
        service = service.strip().lower()
        if domain not in _ALLOWED_DOMAINS or service not in _ALLOWED_SERVICES:
            raise ValueError(f"Service {domain}.{service} is not allowlisted for voice control.")
        payload = {"entity_id": entity_id}
        if data:
            payload.update(data)
        result = self._request("POST", f"/api/services/{domain}/{service}", payload)
        changed = []
        for item in result if isinstance(result, list) else []:
            if isinstance(item, dict) and item.get("entity_id"):
                changed.append({"entity_id": item["entity_id"], "state": item.get("state")})
        return {"ok": True, "domain": domain, "service": service,
                "entity_id": entity_id, "changed": changed}


_client: HomeAssistantClient | None = None


def get_home_assistant() -> HomeAssistantClient:
    global _client
    if _client is None:
        _client = HomeAssistantClient()
    return _client

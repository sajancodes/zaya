"""Tuya Cloud OpenAPI v2.0 Client for Zaya.
Created and developed by Sajan Rai.

Provides zero-dependency HTTPS control for Smart Life / Tuya Smart switches,
lights, plugs, and multi-gang relays over the internet using Tuya's official
OpenAPI v2.0 HMAC-SHA256 signing protocol.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from core.runtime_paths import mutable_path

logger = logging.getLogger(__name__)

_CONFIG_PATH = mutable_path(Path(__file__).resolve().parents[1] / "config" / "api_keys.json")

TUYA_REGION_URLS: dict[str, str] = {
    "us": "https://openapi.tuyaus.com",
    "us-west": "https://openapi.tuyaus.com",
    "us-east": "https://openapi-ueaz.tuyaus.com",
    "eu": "https://openapi.tuyaeu.com",
    "eu-central": "https://openapi.tuyaeu.com",
    "eu-west": "https://openapi-weaz.tuyaeu.com",
    "cn": "https://openapi.tuyacn.com",
    "in": "https://openapi.tuyain.com",
    "sg": "https://openapi-sg.iotbing.com",
}


class TuyaAPIError(RuntimeError):
    """Raised when Tuya Cloud OpenAPI returns an error or cannot be reached."""

    def __init__(self, message: str, code: int | str | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TuyaConfig:
    """Configuration for Tuya Cloud OpenAPI."""

    client_id: str = ""
    client_secret: str = ""
    region: str = "in"
    uid: str = ""
    base_url: str = ""

    @property
    def resolved_base_url(self) -> str:
        if self.base_url.strip():
            return self.base_url.strip().rstrip("/")
        return TUYA_REGION_URLS.get(self.region.strip().lower(), TUYA_REGION_URLS["in"])

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id.strip() and self.client_secret.strip())


def load_tuya_config(config_path: Optional[Path] = None) -> TuyaConfig:
    """Load Tuya Cloud credentials from config/api_keys.json and environment variables."""
    path = config_path or _CONFIG_PATH
    block: dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                candidate = raw.get("tuya")
                if not isinstance(candidate, dict):
                    plugin_cfg = raw.get("plugin_config")
                    if isinstance(plugin_cfg, dict) and isinstance(plugin_cfg.get("tuya"), dict):
                        candidate = plugin_cfg.get("tuya")
                if isinstance(candidate, dict):
                    block = candidate
        except Exception as exc:
            logger.warning("Failed to read Tuya config from %s: %s", path, exc)

    client_id = str(os.environ.get("TUYA_CLIENT_ID") or block.get("client_id") or "").strip()
    client_secret = str(os.environ.get("TUYA_CLIENT_SECRET") or block.get("client_secret") or "").strip()
    region = str(os.environ.get("TUYA_REGION") or block.get("region") or "in").strip().lower()
    uid = str(os.environ.get("TUYA_UID") or block.get("uid") or "").strip()
    base_url = str(os.environ.get("TUYA_BASE_URL") or block.get("base_url") or "").strip()

    return TuyaConfig(
        client_id=client_id,
        client_secret=client_secret,
        region=region,
        uid=uid,
        base_url=base_url,
    )


def save_tuya_config(
    client_id: str,
    client_secret: str,
    region: str = "in",
    uid: str = "",
    base_url: str = "",
    config_path: Optional[Path] = None,
) -> TuyaConfig:
    """Persist Tuya Cloud credentials to config/api_keys.json without disturbing other keys."""
    path = config_path or _CONFIG_PATH
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:
            logger.warning("Could not parse existing %s while saving Tuya config: %s", path, exc)

    tuya_block: dict[str, Any] = {
        "client_id": client_id.strip(),
        "client_secret": client_secret.strip(),
        "region": (region or "in").strip().lower(),
    }
    if uid.strip():
        tuya_block["uid"] = uid.strip()
    if base_url.strip():
        tuya_block["base_url"] = base_url.strip().rstrip("/")

    data["tuya"] = tuya_block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    return TuyaConfig(
        client_id=tuya_block["client_id"],
        client_secret=tuya_block["client_secret"],
        region=tuya_block["region"],
        uid=tuya_block.get("uid", ""),
        base_url=tuya_block.get("base_url", ""),
    )


class TuyaCloudClient:
    """Thread-safe Tuya Cloud OpenAPI v2.0 client."""

    def __init__(self, config: Optional[TuyaConfig] = None) -> None:
        self.config = config or load_tuya_config()
        self._lock = threading.RLock()
        self._conn_lock = threading.Lock()
        self._conn: Optional[http.client.HTTPSConnection] = None
        self._conn_host: str = ""
        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._token_uid: str = ""

    @property
    def is_configured(self) -> bool:
        return self.config.is_configured

    def reload_config(self, config: Optional[TuyaConfig] = None) -> None:
        with self._lock:
            self.config = config or load_tuya_config()
            self._access_token = ""
            self._token_expires_at = 0.0
            self._token_uid = ""
        with self._conn_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
                self._conn_host = ""

    def warm_up(self) -> bool:
        """Pre-establish TLS connection and cache access_token in the background."""
        if not self.is_configured:
            return False
        try:
            self.get_token()
            return True
        except Exception as exc:
            logger.debug("Tuya warm_up failed: %s", exc)
            return False

    def _get_connection(self, host: str, port: Optional[int]) -> http.client.HTTPSConnection:
        if self._conn is None or self._conn_host != host:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
            self._conn = http.client.HTTPSConnection(host, port=port, timeout=6.0)
            self._conn_host = host
        return self._conn

    def _build_signed_headers(
        self,
        method: str,
        path_with_query: str,
        body_bytes: bytes = b"",
        access_token: str = "",
        timestamp_ms: Optional[str] = None,
    ) -> dict[str, str]:
        """Compute Tuya OpenAPI v2.0 HMAC-SHA256 signature headers."""
        t_ms = timestamp_ms or str(int(time.time() * 1000))
        content_hash = hashlib.sha256(body_bytes).hexdigest()
        string_to_sign = f"{method.upper()}\n{content_hash}\n\n{path_with_query}"
        sign_payload = f"{self.config.client_id}{access_token}{t_ms}{string_to_sign}"
        signature = (
            hmac.new(
                self.config.client_secret.encode("utf-8"),
                sign_payload.encode("utf-8"),
                hashlib.sha256,
            )
            .hexdigest()
            .upper()
        )
        headers = {
            "client_id": self.config.client_id,
            "sign": signature,
            "t": t_ms,
            "sign_method": "HMAC-SHA256",
        }
        if access_token:
            headers["access_token"] = access_token
        if body_bytes:
            headers["Content-Type"] = "application/json"
        return headers

    def _raw_request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
        access_token: str = "",
    ) -> dict[str, Any]:
        """Execute a signed HTTPS request using a pooled keep-alive connection."""
        if not self.is_configured:
            raise TuyaAPIError(
                "Tuya Cloud credentials are not configured. Set client_id and client_secret in config/api_keys.json under 'tuya'."
            )

        path_with_query = path
        if params:
            sorted_items = sorted((str(k), str(v)) for k, v in params.items() if v is not None)
            if sorted_items:
                path_with_query = f"{path}?{urllib.parse.urlencode(sorted_items)}"

        body_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else b""
        headers = self._build_signed_headers(
            method=method,
            path_with_query=path_with_query,
            body_bytes=body_bytes,
            access_token=access_token,
        )
        headers["Connection"] = "keep-alive"

        parsed = urllib.parse.urlsplit(self.config.resolved_base_url)
        host = parsed.hostname or "openapi.tuyain.com"
        port = parsed.port

        with self._conn_lock:
            last_exc: Optional[Exception] = None
            for attempt in range(2):
                conn = self._get_connection(host, port)
                try:
                    conn.request(
                        method.upper(),
                        path_with_query,
                        body=body_bytes if body is not None else None,
                        headers=headers,
                    )
                    resp = conn.getresponse()
                    raw_text = resp.read().decode("utf-8")
                    if resp.status >= 400:
                        raise TuyaAPIError(f"Tuya HTTP {resp.status}: {raw_text}", code=resp.status)
                    return json.loads(raw_text)
                except (http.client.HTTPException, OSError) as exc:
                    last_exc = exc
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self._conn = None
                    if attempt == 0:
                        continue
                    raise TuyaAPIError(
                        f"Failed to reach Tuya Cloud ({self.config.resolved_base_url}): {exc}"
                    ) from exc
                except TuyaAPIError:
                    raise
                except Exception as exc:
                    raise TuyaAPIError(f"Tuya request failed: {exc}") from exc
            raise TuyaAPIError(f"Tuya request failed: {last_exc}")

    def get_token(self, force_refresh: bool = False) -> str:
        """Return a valid Tuya Cloud access_token, refreshing if needed."""
        with self._lock:
            now = time.time()
            if not force_refresh and self._access_token and now < self._token_expires_at:
                return self._access_token

            resp = self._raw_request("GET", "/v1.0/token", params={"grant_type": 1})
            if not resp.get("success"):
                raise TuyaAPIError(
                    f"Tuya token request failed: {resp.get('msg', 'Unknown error')}",
                    code=resp.get("code"),
                )
            result = resp.get("result") or {}
            token = str(result.get("access_token") or "")
            if not token:
                raise TuyaAPIError("Tuya token response did not include access_token.")

            expire_time = int(result.get("expire_time") or 7200)
            self._access_token = token
            self._token_expires_at = now + max(60, expire_time - 60)
            if result.get("uid"):
                self._token_uid = str(result["uid"])
            return token

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Execute an authenticated Tuya API request with automatic token refresh on code 1010."""
        token = self.get_token()
        resp = self._raw_request(method, path, params=params, body=body, access_token=token)
        if not resp.get("success") and resp.get("code") == 1010:
            token = self.get_token(force_refresh=True)
            resp = self._raw_request(method, path, params=params, body=body, access_token=token)

        if not resp.get("success"):
            raise TuyaAPIError(
                f"Tuya API error ({resp.get('code')}): {resp.get('msg', 'Unknown error')}",
                code=resp.get("code"),
            )
        return resp.get("result")

    def list_devices(self) -> list[dict[str, Any]]:
        """List devices linked to the Tuya Cloud project / Smart Life account."""
        self.get_token()
        uid = self.config.uid
        if uid:
            result = self._request("GET", f"/v1.0/users/{uid}/devices")
            if isinstance(result, list):
                return result
            if isinstance(result, dict) and isinstance(result.get("list"), list):
                return result["list"]
            return []

        # Default: Cloud Thing Device list (works without explicit App UID).
        # Keep paging until a short page signals there is nothing left.
        page_size = 20
        page = 1
        devices: list[dict[str, Any]] = []
        while True:
            result = self._request(
                "GET",
                "/v2.0/cloud/thing/device",
                params={"page_size": page_size, "page": page},
            )
            if isinstance(result, list):
                page_items = result
            elif isinstance(result, dict) and isinstance(result.get("list"), list):
                page_items = result["list"]
            else:
                break
            devices.extend(page_items)
            if len(page_items) < page_size:
                break
            page += 1
            # Defensive cap in case the API ignores the page parameter.
            if page > 100:
                logger.warning("Stopping Tuya device pagination after 100 pages.")
                break
        return devices

    def get_device_status(self, device_id: str) -> list[dict[str, Any]]:
        """Fetch live Data Point (DP) status list for a Tuya device."""
        result = self._request("GET", f"/v1.0/iot-03/devices/{device_id}/status")
        return result if isinstance(result, list) else []

    def send_commands(self, device_id: str, commands: list[dict[str, Any]]) -> bool:
        """Send Data Point (DP) commands to a Tuya device."""
        result = self._request(
            "POST",
            f"/v1.0/iot-03/devices/{device_id}/commands",
            body={"commands": commands},
        )
        return bool(result) if result is not None else True


_tuya_client: Optional[TuyaCloudClient] = None
_tuya_lock = threading.Lock()


def get_tuya_client() -> TuyaCloudClient:
    """Return the singleton TuyaCloudClient instance."""
    global _tuya_client
    with _tuya_lock:
        if _tuya_client is None:
            _tuya_client = TuyaCloudClient()
        return _tuya_client

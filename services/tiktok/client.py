"""TikTok Open API Client for messaging, comments, and OAuth token management.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, Optional
import urllib.parse
import requests

from core.runtime_paths import get_app_root
from services.tiktok.models import TikTokConfig

logger = logging.getLogger("zaya.tiktok.client")


class TikTokClient:
    def __init__(self, config: TikTokConfig, session: Optional[requests.Session] = None) -> None:
        self.config = config
        self.session = session or requests.Session()
        self.base_url = "https://open.tiktokapis.com/v2"
        self.rate_limited_until: float = 0.0

    def _headers(self) -> Dict[str, str]:
        token = self.config.access_token.strip()
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "Accept": "application/json",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def get_authorization_url(
        self,
        redirect_uri: str,
        scopes: Optional[str] = None,
        state: str = "zaya_tiktok_auth",
    ) -> str:
        """Generate the TikTok OAuth2 authorization URL for account connection."""
        scope_list = scopes or "user.info.basic,im.direct_message,video.comment.read,video.comment.write"
        params = {
            "client_key": self.config.client_key.strip(),
            "scope": scope_list,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
        }
        return f"https://www.tiktok.com/v2/auth/authorize/?{urllib.parse.urlencode(params)}"

    def exchange_code_for_token(self, code: str, redirect_uri: str) -> Dict[str, Any]:
        """Exchange an OAuth2 authorization code for access and refresh tokens."""
        url = f"{self.base_url}/oauth/token/"
        data = {
            "client_key": self.config.client_key.strip(),
            "client_secret": self.config.client_secret.strip(),
            "code": code.strip(),
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri.strip(),
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        try:
            resp = self.session.post(url, data=data, headers=headers, timeout=12)
            res_data = resp.json()
            if resp.status_code == 200 and "access_token" in res_data.get("data", res_data):
                token_info = res_data.get("data", res_data)
                self.config.access_token = token_info.get("access_token", "")
                self.config.refresh_token = token_info.get("refresh_token", "")
                self.config.open_id = token_info.get("open_id", "")
                self._save_token_to_config()
                return {"success": True, "data": token_info}
            return {"success": False, "error": res_data.get("message") or res_data}
        except Exception as e:
            logger.error(f"Failed to exchange TikTok code for token: {e}")
            return {"success": False, "error": str(e)}

    def refresh_access_token(self) -> Dict[str, Any]:
        """Refresh an expired access token using the stored refresh token."""
        if not self.config.refresh_token:
            return {"success": False, "error": "No refresh_token configured."}
        url = f"{self.base_url}/oauth/token/"
        data = {
            "client_key": self.config.client_key.strip(),
            "client_secret": self.config.client_secret.strip(),
            "grant_type": "refresh_token",
            "refresh_token": self.config.refresh_token.strip(),
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        try:
            resp = self.session.post(url, data=data, headers=headers, timeout=12)
            res_data = resp.json()
            if resp.status_code == 200 and "access_token" in res_data.get("data", res_data):
                token_info = res_data.get("data", res_data)
                self.config.access_token = token_info.get("access_token", "")
                self.config.refresh_token = token_info.get("refresh_token", "")
                self._save_token_to_config()
                return {"success": True, "data": token_info}
            return {"success": False, "error": res_data.get("message") or res_data}
        except Exception as e:
            logger.error(f"Failed to refresh TikTok access token: {e}")
            return {"success": False, "error": str(e)}

    def _save_token_to_config(self) -> None:
        try:
            cfg_path = get_app_root() / "config" / "tiktok.json"
            if cfg_path.exists():
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                data["access_token"] = self.config.access_token
                data["refresh_token"] = self.config.refresh_token
                if self.config.open_id:
                    data["open_id"] = self.config.open_id
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                logger.info("Persisted refreshed TikTok tokens into config/tiktok.json.")
        except Exception as e:
            logger.warning(f"Could not persist TikTok tokens to config: {e}")

    def send_direct_message(
        self,
        recipient_open_id: str,
        text: str,
        conversation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send a direct message to a user via TikTok Messaging API."""
        now = time.monotonic()
        if now < self.rate_limited_until:
            wait_sec = round(self.rate_limited_until - now, 1)
            return {"success": False, "error": f"Rate limit active. Please wait {wait_sec}s."}

        url = f"{self.base_url}/im/message/send/"
        payload: Dict[str, Any] = {
            "recipient_open_id": recipient_open_id.strip(),
            "message_type": "text",
            "content": {
                "text": text.strip(),
            },
        }
        if conversation_id:
            payload["conversation_id"] = conversation_id.strip()

        try:
            resp = self.session.post(url, json=payload, headers=self._headers(), timeout=10)
            if resp.status_code == 429:
                self.rate_limited_until = time.monotonic() + 30.0
                return {"success": False, "error": "TikTok Rate limit (429) hit."}

            data = resp.json() if resp.content else {}
            if resp.status_code in {200, 201} and data.get("error", {}).get("code") in {None, 0, "ok"}:
                msg_id = data.get("data", {}).get("message_id")
                if not msg_id:
                    return {"success": False, "delivery": "unknown", "error": "Provider returned no message_id."}
                return {"success": True, "message_id": msg_id, "data": data}
            return {
                "success": False,
                "error": data.get("error", {}).get("message") or f"HTTP {resp.status_code}: {resp.text}",
                "status_code": resp.status_code,
            }
        except Exception as e:
            logger.error(f"Error sending TikTok DM: {e}")
            return {"success": False, "error": str(e)}

    def reply_to_comment(
        self,
        comment_id: str,
        video_id: str,
        text: str,
    ) -> Dict[str, Any]:
        """Reply to a video comment via TikTok Comments API."""
        url = f"{self.base_url}/video/comment/reply/"
        payload = {
            "video_id": video_id.strip(),
            "comment_id": comment_id.strip(),
            "text": text.strip(),
        }
        try:
            resp = self.session.post(url, json=payload, headers=self._headers(), timeout=10)
            data = resp.json() if resp.content else {}
            if resp.status_code in {200, 201} and data.get("error", {}).get("code") in {None, 0, "ok"}:
                reply_id = data.get("data", {}).get("reply_id")
                if not reply_id:
                    return {"success": False, "delivery": "unknown", "error": "Provider returned no reply_id."}
                return {"success": True, "reply_id": reply_id, "data": data}
            return {
                "success": False,
                "error": data.get("error", {}).get("message") or f"HTTP {resp.status_code}: {resp.text}",
                "status_code": resp.status_code,
            }
        except Exception as e:
            logger.error(f"Error replying to TikTok comment: {e}")
            return {"success": False, "error": str(e)}

    def get_user_info(self) -> Dict[str, Any]:
        """Fetch basic profile information for the authenticated TikTok user."""
        url = f"{self.base_url}/user/info/"
        params = {"fields": "open_id,union_id,avatar_url,display_name,bio_description,profile_deep_link,is_verified"}
        try:
            resp = self.session.get(url, params=params, headers=self._headers(), timeout=10)
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and data.get("error", {}).get("code") in {None, 0, "ok"}:
                return {"success": True, "user": data.get("data", {}).get("user", {})}
            return {"success": False, "error": data.get("error", {}).get("message") or resp.text}
        except Exception as e:
            return {"success": False, "error": str(e)}

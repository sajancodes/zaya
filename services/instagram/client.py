"""Meta Graph API Client for Instagram Messaging.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional
import requests

from services.instagram.models import InstagramConfig

logger = logging.getLogger("zaya.instagram.client")


class InstagramClient:
    def __init__(self, config: InstagramConfig, session: Optional[requests.Session] = None) -> None:
        self.config = config
        self.session = session or requests.Session()
        self.base_url = f"https://graph.facebook.com/{self.config.graph_api_version}"

    def _headers(self, use_system_token: bool = False) -> Dict[str, str]:
        token = (
            (self.config.system_user_token or self.config.page_access_token)
            if use_system_token
            else (self.config.page_access_token or self.config.system_user_token)
        ).strip()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @property
    def messages_url(self) -> str:
        target = self.config.page_id.strip() or "me"
        return f"{self.base_url}/{target}/messages"

    def send_message(self, recipient_id: str, text: str) -> Dict[str, Any]:
        """Send a text DM to an Instagram user (IGSID)."""
        if not recipient_id or not text:
            raise ValueError("recipient_id and text cannot be empty")

        url = self.messages_url
        payload = {
            "recipient": {"id": str(recipient_id)},
            "message": {"text": str(text)[:1000]},  # Meta DM text limit
        }

        try:
            resp = self.session.post(url, headers=self._headers(), json=payload, timeout=15)
            data = resp.json()
            if not resp.ok or "error" in data:
                err = data.get("error", {})
                logger.error(f"Meta Graph API error sending message to {recipient_id}: {err}")
                return {
                    "success": False,
                    "error": err.get("message", f"HTTP {resp.status_code}"),
                    "code": err.get("code"),
                    "raw": data,
                }
            return {
                "success": True,
                "message_id": data.get("message_id") or data.get("mid"),
                "recipient_id": data.get("recipient_id"),
                "raw": data,
            }
        except requests.RequestException as e:
            logger.error(f"Network error sending message to {recipient_id}: {e}")
            return {"success": False, "error": str(e)}

    def send_action(self, recipient_id: str, action: str) -> Dict[str, Any]:
        """Send a sender action: typing_on, typing_off, mark_seen."""
        if action not in {"typing_on", "typing_off", "mark_seen"}:
            raise ValueError(f"Unsupported sender action '{action}'")

        url = self.messages_url
        payload = {
            "recipient": {"id": str(recipient_id)},
            "sender_action": action,
        }

        try:
            resp = self.session.post(url, headers=self._headers(), json=payload, timeout=10)
            data = resp.json()
            if not resp.ok or "error" in data:
                return {"success": False, "error": data.get("error", {}).get("message")}
            return {"success": True, "raw": data}
        except requests.RequestException as e:
            return {"success": False, "error": str(e)}

    def get_user_profile(self, user_id: str) -> Dict[str, Any]:
        """Fetch basic public profile information for an Instagram user."""
        url = f"{self.base_url}/{user_id}"
        params = {"fields": "name,username,profile_pic"}
        try:
            resp = self.session.get(url, headers=self._headers(), params=params, timeout=10)
            data = resp.json()
            if not resp.ok or "error" in data:
                return {}
            return data
        except requests.RequestException:
            return {}

    def fetch_latest_conversations(self, limit: int = 5) -> list[Dict[str, Any]]:
        """Fetch active Instagram conversation threads."""
        ig_id = self.config.instagram_account_id.strip()
        if not ig_id:
            return []
        url = f"{self.base_url}/{ig_id}/conversations"
        params = {"limit": limit}
        try:
            resp = self.session.get(url, headers=self._headers(use_system_token=True), params=params, timeout=8)
            data = resp.json()
            return data.get("data", []) if resp.ok else []
        except requests.RequestException:
            return []

    def fetch_thread_latest_message(self, thread_id: str) -> Optional[Dict[str, Any]]:
        """Fetch the single latest message from a thread."""
        if not thread_id:
            return None
        url = f"{self.base_url}/{thread_id}"
        params = {"fields": "messages.limit(1){id,from,to,message,created_time}"}
        try:
            resp = self.session.get(url, headers=self._headers(use_system_token=True), params=params, timeout=8)
            data = resp.json()
            messages = data.get("messages", {}).get("data", [])
            return messages[0] if messages else None
        except requests.RequestException:
            return None

    def verify_account(self) -> Dict[str, Any]:
        """Test the Page Access Token and retrieve connected Instagram account info."""
        target = self.config.page_id.strip() or "me"
        url = f"{self.base_url}/{target}"
        params = {"fields": "id,name,instagram_business_account"}
        try:
            resp = self.session.get(url, headers=self._headers(), params=params, timeout=10)
            data = resp.json()
            if not resp.ok or "error" in data:
                err = data.get("error", {})
                return {
                    "valid": False,
                    "error": err.get("message", f"HTTP {resp.status_code}"),
                    "code": err.get("code"),
                }
            ig_acc = data.get("instagram_business_account", {})
            return {
                "valid": True,
                "page_id": data.get("id"),
                "page_name": data.get("name"),
                "instagram_account_id": ig_acc.get("id") if isinstance(ig_acc, dict) else None,
            }
        except requests.RequestException as e:
            return {"valid": False, "error": str(e)}

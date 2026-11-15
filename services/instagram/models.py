"""Instagram data models for Zaya.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import time
from typing import Any, Dict, List, Optional


@dataclass
class InstagramConfig:
    """Configuration for Meta Graph API and Instagram webhook."""
    page_access_token: str = ""
    system_user_token: str = ""
    instagram_account_id: str = ""
    page_id: str = ""
    app_secret: str = ""
    verify_token: str = "zaya_ig_webhook_verify_token"
    webhook_port: int = 8085
    webhook_path: str = "/webhook/instagram"
    ngrok_domain: str = "nikolai-terministic-accessarily.ngrok-free.dev"
    auto_tunnel: bool = True
    auto_reply: bool = True
    quiet_seconds: float = 2.0
    poll_interval: float = 3.0
    graph_api_version: str = "v21.0"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> InstagramConfig:
        return cls(
            page_access_token=str(data.get("page_access_token") or "").strip(),
            system_user_token=str(data.get("system_user_token") or "").strip(),
            instagram_account_id=str(data.get("instagram_account_id") or "").strip(),
            page_id=str(data.get("page_id") or "").strip(),
            app_secret=str(data.get("app_secret") or "").strip(),
            verify_token=str(data.get("verify_token") or "zaya_ig_webhook_verify_token").strip(),
            webhook_port=int(data.get("webhook_port") or 8085),
            webhook_path=str(data.get("webhook_path") or "/webhook/instagram").strip(),
            ngrok_domain=str(data.get("ngrok_domain") or "nikolai-terministic-accessarily.ngrok-free.dev").strip(),
            auto_tunnel=bool(data.get("auto_tunnel", True)),
            auto_reply=bool(data.get("auto_reply", True)),
            quiet_seconds=float(data.get("quiet_seconds", 2.0)),
            poll_interval=float(data.get("poll_interval", 3.0)),
            graph_api_version=str(data.get("graph_api_version") or "v21.0").strip(),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class InstagramMessage:
    """A direct message on Instagram."""
    message_id: str  # mid
    chat_id: str     # sender or recipient igsid depending on direction
    sender_id: str   # igsid of sender
    recipient_id: str
    text: str
    timestamp: float = field(default_factory=time.time)
    direction: str = "incoming"  # "incoming" | "outgoing"
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    handled: bool = False
    ai_generated: bool = False
    reply_to_id: Optional[str] = None
    raw_payload: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class InstagramContact:
    """An Instagram user profile."""
    contact_id: str  # igsid
    username: str = ""
    name: str = ""
    profile_pic: str = ""
    notes: str = ""
    first_seen_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

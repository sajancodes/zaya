"""TikTok data models for Zaya.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import time
from typing import Any, Dict, List, Optional


@dataclass
class TikTokConfig:
    """Configuration for TikTok for Developers API and webhook receiver."""
    client_key: str = ""
    client_secret: str = ""
    access_token: str = ""
    refresh_token: str = ""
    open_id: str = ""
    verify_token: str = "zaya_tiktok_webhook_verify_token"
    webhook_port: int = 8086
    webhook_path: str = "/webhook/tiktok"
    ngrok_domain: str = "nikolai-terministic-accessarily.ngrok-free.dev"
    auto_tunnel: bool = False
    auto_reply: bool = True
    auto_reply_dms: bool = True
    auto_reply_comments: bool = True
    quiet_seconds: float = 2.0
    poll_interval: float = 25.0
    api_version: str = "v2"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> TikTokConfig:
        return cls(
            client_key=str(data.get("client_key") or "").strip(),
            client_secret=str(data.get("client_secret") or "").strip(),
            access_token=str(data.get("access_token") or "").strip(),
            refresh_token=str(data.get("refresh_token") or "").strip(),
            open_id=str(data.get("open_id") or "").strip(),
            verify_token=str(data.get("verify_token") or "zaya_tiktok_webhook_verify_token").strip(),
            webhook_port=int(data.get("webhook_port") or 8086),
            webhook_path=str(data.get("webhook_path") or "/webhook/tiktok").strip(),
            ngrok_domain=str(data.get("ngrok_domain") or "nikolai-terministic-accessarily.ngrok-free.dev").strip(),
            auto_tunnel=bool(data.get("auto_tunnel", False)),
            auto_reply=bool(data.get("auto_reply", True)),
            auto_reply_dms=bool(data.get("auto_reply_dms", True)),
            auto_reply_comments=bool(data.get("auto_reply_comments", True)),
            quiet_seconds=float(data.get("quiet_seconds", 2.0)),
            poll_interval=float(data.get("poll_interval", 25.0)),
            api_version=str(data.get("api_version") or "v2").strip(),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TikTokMessage:
    """A direct message on TikTok."""
    message_id: str
    chat_id: str         # sender or recipient open_id depending on direction
    sender_id: str       # open_id of sender
    recipient_id: str    # open_id of recipient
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
class TikTokComment:
    """A comment on a TikTok video."""
    comment_id: str
    video_id: str
    user_id: str
    username: str
    text: str
    timestamp: float = field(default_factory=time.time)
    parent_comment_id: Optional[str] = None
    handled: bool = False
    ai_generated_reply: Optional[str] = None
    reply_id: Optional[str] = None
    raw_payload: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TikTokContact:
    """A TikTok user profile."""
    contact_id: str      # open_id
    username: str = ""
    display_name: str = ""
    avatar_url: str = ""
    saved_name: str = ""
    relationship: str = ""
    emotional_tone: str = ""
    notes: str = ""
    first_seen_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

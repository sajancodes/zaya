"""TikTok Chat and Comment Simulation for Zaya.
Created and developed by Sajan Rai for Zaya.

Maintains live simulated chat and comment environments with full conversational timelines,
relationship/emotional profiling, persistent contact memory, and live seen/unseen state.
"""
from __future__ import annotations

import datetime
import json
import logging
import time
from typing import Any, Dict, List, Optional

from services.tiktok.client import TikTokClient
from services.tiktok.models import TikTokComment, TikTokContact, TikTokMessage
from services.tiktok.store import TikTokStore

logger = logging.getLogger("zaya.tiktok.simulation")

RELATIONSHIP_PRESETS = {
    "friend": {
        "relationship": "close friend",
        "emotional_tone": "informal, humorous, trusting, candid banter",
    },
    "creator": {
        "relationship": "fellow content creator / tech influencer",
        "emotional_tone": "creative, collaborative, energetic, supportive",
    },
    "sponsor": {
        "relationship": "brand sponsor / business partner",
        "emotional_tone": "professional, courteous, commercial, organized",
    },
    "follower": {
        "relationship": "community follower / fan",
        "emotional_tone": "welcoming, engaging, appreciative, encouraging",
    },
}


class TikTokChatSimulator:
    def __init__(self, store: TikTokStore, client: Optional[TikTokClient] = None) -> None:
        self.store = store
        self.client = client

    def _resolve_id(self, identifier: str) -> str:
        res = self.store.resolve_contact(identifier)
        if res and res.get("contact_id"):
            return str(res["contact_id"])
        return identifier.strip().lstrip("@")

    def create_or_update_contact(
        self,
        identifier: str,
        username: str = "",
        display_name: str = "",
        saved_name: str = "",
        relationship_preset: str = "follower",
        custom_relationship: str = "",
        custom_tone: str = "",
        notes: str = "",
    ) -> Dict[str, Any]:
        """Create or update a simulated TikTok contact."""
        cid = self._resolve_id(identifier)
        clean_user = username.strip().lstrip("@") or cid
        preset = RELATIONSHIP_PRESETS.get(relationship_preset.lower(), RELATIONSHIP_PRESETS["follower"])

        contact = TikTokContact(
            contact_id=cid,
            username=clean_user,
            display_name=display_name.strip() or clean_user,
            saved_name=saved_name.strip() or display_name.strip() or clean_user,
            relationship=custom_relationship.strip() or preset["relationship"],
            emotional_tone=custom_tone.strip() or preset["emotional_tone"],
            notes=notes.strip(),
            first_seen_at=time.time(),
            last_seen_at=time.time(),
        )
        self.store.upsert_contact(contact)
        return self.store.get_contact(cid) or contact.to_dict()

    def simulate_incoming_message(
        self,
        identifier: str,
        text: str,
        message_id: Optional[str] = None,
        username: str = "",
    ) -> Dict[str, Any]:
        """Simulate an incoming direct message from a TikTok user."""
        cid = self._resolve_id(identifier)
        if username:
            self.create_or_update_contact(cid, username=username)

        mid = message_id or f"sim_tt_{int(time.time()*1000)}"
        msg = TikTokMessage(
            message_id=mid,
            chat_id=cid,
            sender_id=cid,
            recipient_id="me",
            text=text,
            timestamp=time.time(),
            direction="incoming",
            handled=False,
        )
        inserted = self.store.save_message(msg)
        return {"inserted": inserted, "message": msg.to_dict(), "chat_id": cid}

    def simulate_incoming_comment(
        self,
        video_id: str,
        text: str,
        username: str = "creator_fan",
        comment_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Simulate an incoming comment on a TikTok video."""
        cid = comment_id or f"sim_cmt_{int(time.time()*1000)}"
        cmt = TikTokComment(
            comment_id=cid,
            video_id=video_id,
            user_id=f"user_{username}",
            username=username,
            text=text,
            timestamp=time.time(),
            handled=False,
        )
        inserted = self.store.save_comment(cmt)
        return {"inserted": inserted, "comment": cmt.to_dict()}

    def get_timeline(self, identifier: str, limit: int = 20) -> Dict[str, Any]:
        """Retrieve simulated chat timeline with profile metadata."""
        cid = self._resolve_id(identifier)
        contact = self.store.get_contact(cid)
        chat = self.store.get_chat(cid)
        messages = self.store.get_conversation(cid, limit=limit)
        return {
            "chat_id": cid,
            "contact": contact,
            "chat": chat,
            "messages": messages,
            "total_messages": len(messages),
        }

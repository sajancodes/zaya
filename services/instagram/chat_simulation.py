"""Instagram Chat Simulation and Emotional Contact Intelligence for Zaya.
Created and developed by Sajan Rai for Zaya.

Maintains live simulated chat environments with full conversational timelines,
relationship/emotional profiling, persistent contact memory, and live seen/unseen state.
"""
from __future__ import annotations

import datetime
import json
import logging
import time
from typing import Any, Dict, List, Optional

from services.instagram.client import InstagramClient
from services.instagram.store import InstagramStore

logger = logging.getLogger("zaya.instagram.simulation")

RELATIONSHIP_PRESETS = {
    "friend": {
        "relationship": "close friend",
        "emotional_tone": "informal, humorous, trusting, candid banter",
    },
    "collaborator": {
        "relationship": "professional collaborator / developer peer",
        "emotional_tone": "productive, respectful, technical, friendly",
    },
    "client": {
        "relationship": "business client / partner",
        "emotional_tone": "professional, courteous, helpful, attentive",
    },
    "community": {
        "relationship": "community member / follower",
        "emotional_tone": "welcoming, engaging, appreciative, encouraging",
    },
    "family": {
        "relationship": "family member",
        "emotional_tone": "warm, familial, loving, respectful",
    },
}


class InstagramChatSimulator:
    def __init__(self, store: InstagramStore, client: Optional[InstagramClient] = None) -> None:
        self.store = store
        self.client = client

    def _resolve_id(self, identifier: str) -> str:
        res = self.store.resolve_contact(identifier)
        return res or str(identifier).strip()

    def _parse_aliases(self, raw: Any) -> List[str]:
        if isinstance(raw, list):
            return [str(a).lower().strip() for a in raw if str(a).strip()]
        if isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(a).lower().strip() for a in parsed if str(a).strip()]
            except Exception:
                pass
        return []

    def get_contact_profile(self, identifier: str) -> Dict[str, Any]:
        """Fetch contact profile with emotional relationship, tone, and memory notes."""
        contact_id = self._resolve_id(identifier)
        contact = self.store.get_contact(contact_id)
        chat = self.store.get_chat(contact_id)

        if not contact:
            # Create a stub entry
            username = identifier.lstrip("@") if not identifier.isdigit() else ""
            self.store.update_contact(contact_id=contact_id, username=username)
            contact = self.store.get_contact(contact_id) or {}

        aliases = self._parse_aliases(contact.get("aliases_json"))
        return {
            "contact_id": contact_id,
            "username": contact.get("username") or (chat.get("username") if chat else "") or contact_id,
            "name": contact.get("name") or "",
            "saved_name": contact.get("saved_name") or "",
            "relationship": contact.get("relationship") or "Instagram Contact",
            "emotional_tone": contact.get("emotional_tone") or "Casual, Friendly",
            "notes": contact.get("notes") or "",
            "aliases": aliases,
            "first_seen_at": contact.get("first_seen_at"),
            "last_seen_at": contact.get("last_seen_at"),
        }

    def update_contact_profile(
        self,
        identifier: str,
        *,
        relationship: str = "",
        emotional_tone: str = "",
        notes: str = "",
        saved_name: str = "",
        aliases: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Update and persist relationship, emotional tone, and notes for an Instagram user."""
        contact_id = self._resolve_id(identifier)
        current = self.get_contact_profile(contact_id)

        rel = (relationship or current.get("relationship") or "").strip().lower()
        if rel in RELATIONSHIP_PRESETS:
            preset = RELATIONSHIP_PRESETS[rel]
            relationship = preset["relationship"]
            if not emotional_tone:
                emotional_tone = preset["emotional_tone"]

        relationship = relationship or current.get("relationship", "Instagram Contact")
        emotional_tone = emotional_tone or current.get("emotional_tone", "Casual, Friendly")
        saved_name = saved_name or current.get("saved_name", "")
        notes = notes if notes != "" else current.get("notes", "")

        merged_aliases = set(current.get("aliases", []))
        if aliases:
            merged_aliases.update([str(a).strip().lower() for a in aliases if str(a).strip()])

        self.store.update_contact(
            contact_id=contact_id,
            relationship=relationship,
            emotional_tone=emotional_tone,
            saved_name=saved_name,
            notes=notes,
            aliases_json=json.dumps(list(merged_aliases)),
        )
        return self.get_contact_profile(contact_id)

    def simulate(self, identifier: str, limit: int = 50, mark_as_seen: bool = False) -> Dict[str, Any]:
        """Simulate real-time chat screen, emotional dynamic, history, and seen state."""
        contact_id = self._resolve_id(identifier)
        profile = self.get_contact_profile(contact_id)

        if mark_as_seen:
            self.store.mark_chat_read(contact_id)
            if self.client:
                try:
                    self.client.send_action(contact_id, "mark_seen")
                except Exception:
                    pass

        chat = self.store.get_chat(contact_id) or {}
        raw_messages = self.store.get_conversation(contact_id, limit=limit)

        messages = []
        last_incoming_time = 0.0
        last_outgoing_time = 0.0
        unseen_count = chat.get("unread_count", 0)

        contact_label = profile.get("saved_name") or (f"@{profile['username']}" if profile.get("username") else profile.get("name") or "Contact")

        for m in raw_messages:
            msg = dict(m)
            ts = float(msg.get("timestamp") or 0.0)
            is_out = msg.get("direction") == "outgoing"
            if is_out:
                last_outgoing_time = max(last_outgoing_time, ts)
            else:
                last_incoming_time = max(last_incoming_time, ts)

            try:
                time_str = datetime.datetime.fromtimestamp(ts).strftime("%b %d, %I:%M %p")
            except Exception:
                time_str = str(ts)

            msg["formatted_time"] = time_str
            msg["sender_label"] = "Sajan (Zaya)" if is_out else contact_label
            messages.append(msg)

        who_spoke_last = "owner" if last_outgoing_time >= last_incoming_time else "contact"
        awaiting_reply = (who_spoke_last == "contact")
        seen_by_owner = (unseen_count == 0)
        active_topic = self._summarize_topic(messages)

        screen = self._render_screen(
            profile=profile,
            contact_label=contact_label,
            messages=messages,
            topic=active_topic,
            awaiting_reply=awaiting_reply,
            seen_by_owner=seen_by_owner,
            mode=chat.get("mode", "auto"),
        )

        return {
            "chat_id": contact_id,
            "username": profile.get("username"),
            "contact": profile,
            "state": {
                "seen_by_owner": seen_by_owner,
                "unseen_count": unseen_count,
                "awaiting_owner_reply": awaiting_reply,
                "who_spoke_last": who_spoke_last,
                "active_topic": active_topic,
                "chat_mode": chat.get("mode", "auto"),
            },
            "messages_count": len(messages),
            "messages": messages,
            "screen_simulation": screen,
        }

    def _summarize_topic(self, messages: List[Dict[str, Any]]) -> str:
        if not messages:
            return "No message history recorded."
        recent = messages[-4:]
        snippets = [f"{m['sender_label']}: {m['text'][:50]}" for m in recent if m.get("text")]
        return " | ".join(snippets) if snippets else "Recent message exchange"

    def _render_screen(
        self,
        profile: Dict[str, Any],
        contact_label: str,
        messages: List[Dict[str, Any]],
        topic: str,
        awaiting_reply: bool,
        seen_by_owner: bool,
        mode: str,
    ) -> str:
        lines = [
            f"==================== INSTAGRAM CHAT: {contact_label} ====================",
            f"Relationship: {profile.get('relationship')} | Tone: {profile.get('emotional_tone')}",
            f"Mode: {mode.upper()} | Seen by Sajan: {'Yes' if seen_by_owner else 'No (Unseen DMs)'} | Awaiting Reply: {'Yes' if awaiting_reply else 'No'}",
            f"Active Topic: {topic}",
            "--------------------------------------------------------------------------------",
        ]

        if not messages:
            lines.append("   (No messages in conversation)")
        else:
            for m in messages:
                prefix = f"[{m.get('formatted_time')}] {m.get('sender_label')}:"
                text = m.get("text", "")
                if m.get("direction") == "outgoing":
                    lines.append(f"  {prefix} {text}")
                else:
                    lines.append(f"• {prefix} {text}")

        lines.append("================================================================================")
        return "\n".join(lines)

    def simulate_all(self, limit_per_chat: int = 30) -> Dict[str, Any]:
        """Generate simulation for all active Instagram chats with an executive digest."""
        chats = self.store.list_chats(limit=50)
        simulations = []
        total_unseen = 0
        awaiting_count = 0

        for c in chats:
            sim = self.simulate(c["chat_id"], limit=limit_per_chat, mark_as_seen=False)
            simulations.append(sim)
            if not sim["state"]["seen_by_owner"]:
                total_unseen += sim["state"]["unseen_count"]
            if sim["state"]["awaiting_owner_reply"]:
                awaiting_count += 1

        digest_lines = [
            "==================== INSTAGRAM INBOX DIGEST ====================",
            f"Total Active Conversations: {len(simulations)}",
            f"Awaiting Sajan's Reply: {awaiting_count} | Unseen Messages: {total_unseen}",
            "----------------------------------------------------------------",
        ]
        for s in simulations:
            uname = f"@{s['username']}" if s.get("username") else s["chat_id"]
            stat = "🔴 Awaiting Reply" if s["state"]["awaiting_owner_reply"] else "🟢 Caught Up"
            digest_lines.append(f"• {uname:<22} | {stat:<18} | Topic: {s['state']['active_topic'][:40]}")
        digest_lines.append("================================================================")

        combined_simulation = "\n\n".join([s["screen_simulation"] for s in simulations])
        return {
            "total_chats": len(simulations),
            "awaiting_reply_count": awaiting_count,
            "total_unseen": total_unseen,
            "digest": "\n".join(digest_lines),
            "simulations": simulations,
            "combined_simulation": f"{chr(10).join(digest_lines)}\n\n{combined_simulation}",
        }

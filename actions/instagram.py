"""Zaya tool action for managing Instagram business messaging and chat simulation.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from core.execution_policy import require_owner
from core.tool_result import ToolResult
from services.instagram.service import get_service

logger = logging.getLogger("zaya.actions.instagram")


def instagram(parameters: Dict[str, Any], player=None, **_kwargs) -> ToolResult:
    """Owner tool to inspect Instagram inbox, send messages, change auto-reply modes, and simulate chats."""
    require_owner()
    service = get_service()
    action = str(parameters.get("action") or "status").lower().strip()

    try:
        if action == "status":
            st = service.status()
            summary = (
                f"Instagram Service: {'Active' if st['service_active'] else 'Inactive'}. "
                f"Webhook: {'Listening on port ' + str(st['webhook_port']) if st['webhook_listening'] else 'Stopped'}. "
                f"Auto-reply: {'Enabled' if st['auto_reply_enabled'] else 'Disabled'}. "
                f"Chats: {st['total_chats']}, Unread: {st['total_unread_messages']}."
            )
            return ToolResult("success", summary, st)

        if action == "start":
            service.start()
            st = service.status()
            return ToolResult(
                "success",
                f"Started Instagram service. Listening on port {st['webhook_port']} at {st['webhook_path']}.",
                st,
                side_effect=True,
            )

        if action == "stop":
            service.close()
            return ToolResult("success", "Stopped Instagram service and webhook listener.", side_effect=True)

        if action == "send":
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            text = str(parameters.get("message") or parameters.get("text") or "").strip()
            if not chat_id or not text:
                return ToolResult("failed", "Both 'chat' (user IGSID or @username) and 'message' are required to send an Instagram DM.")

            res = service.send(chat_id, text)
            if res.get("success"):
                return ToolResult(
                    "success",
                    f"Sent message to Instagram user {chat_id}.",
                    res,
                    side_effect=True,
                )
            return ToolResult(
                "failed",
                f"Failed to send Instagram DM: {res.get('error')}",
                res,
            )

        if action in {"inbox", "chats", "recent"}:
            limit = int(parameters.get("limit") or 15)
            chats = service.list_chats(limit=limit)
            summary = f"Found {len(chats)} Instagram conversation(s)."
            return ToolResult("success", summary, {"chats": chats})

        if action in {"conversation", "history", "messages"}:
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            if not chat_id:
                return ToolResult("failed", "'chat' (user IGSID or @username) is required to view conversation history.")
            limit = int(parameters.get("limit") or 20)
            history = service.get_conversation(chat_id, limit=limit)
            service.store.mark_chat_read(chat_id)
            return ToolResult(
                "success",
                f"Retrieved {len(history)} messages for Instagram chat {chat_id}.",
                {"chat_id": chat_id, "messages": history},
            )

        if action == "set_mode":
            chat_id = str(parameters.get("chat") or "").strip()
            mode = str(parameters.get("mode") or "").strip().lower()
            if not chat_id or not mode:
                return ToolResult("failed", "Both 'chat' and 'mode' ('auto', 'manual', 'paused') are required.")
            service.set_mode(chat_id, mode)
            return ToolResult(
                "success",
                f"Updated mode for Instagram chat {chat_id} to '{mode}'.",
                {"chat_id": chat_id, "mode": mode},
                side_effect=True,
            )

        if action in {"simulate_chat", "simulate", "chat_simulation", "chat_context"}:
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            if not chat_id:
                return ToolResult("failed", "'chat' (username, @mention, or IGSID) is required for chat simulation.")
            raw_limit = parameters.get("limit", 50)
            try:
                sim_limit = int(raw_limit) if raw_limit is not None else 50
            except (ValueError, TypeError):
                sim_limit = 50
            mark_seen = bool(parameters.get("mark_seen", False))
            sim = service.simulate(chat_id, limit=sim_limit, mark_as_seen=mark_seen)
            return ToolResult("success", sim["screen_simulation"], sim, side_effect=mark_seen)

        if action in {"simulate_all", "all_chats"}:
            raw_limit = parameters.get("limit", 30)
            try:
                sim_limit = int(raw_limit) if raw_limit is not None else 30
            except (ValueError, TypeError):
                sim_limit = 30
            res = service.simulate_all(limit_per_chat=sim_limit)
            return ToolResult("success", res["combined_simulation"], res)

        if action in {"contact_profile", "profile"}:
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            if not chat_id:
                return ToolResult("failed", "'chat' (username, @mention, or IGSID) is required to view contact profile.")
            prof = service.get_contact_profile(chat_id)
            summary = (
                f"Instagram contact profile for @{prof.get('username') or prof.get('contact_id')}: "
                f"relationship={prof.get('relationship')}, tone={prof.get('emotional_tone')}, "
                f"saved_name={prof.get('saved_name') or 'None'}."
            )
            return ToolResult("success", summary, prof)

        if action == "update_contact":
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            if not chat_id:
                return ToolResult("failed", "'chat' (username, @mention, or IGSID) is required to update contact profile.")
            prof = service.update_contact_profile(
                chat_id,
                relationship=str(parameters.get("relationship") or ""),
                emotional_tone=str(parameters.get("emotional_tone") or ""),
                notes=str(parameters.get("notes") or ""),
                saved_name=str(parameters.get("saved_name") or ""),
                aliases=parameters.get("aliases"),
            )
            summary = (
                f"Updated profile for @{prof.get('username') or prof.get('contact_id')}: "
                f"relationship='{prof.get('relationship')}', tone='{prof.get('emotional_tone')}'."
            )
            return ToolResult("success", summary, prof, side_effect=True)

        if action in {"mark_seen", "mark_read"}:
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            if chat_id:
                resolved = service.store.resolve_contact(chat_id) or chat_id
                service.store.mark_chat_read(resolved)
                try:
                    service.client.send_action(resolved, "mark_seen")
                except Exception:
                    pass
                return ToolResult(
                    "success",
                    f"Marked Instagram chat '{chat_id}' as seen. Unread count reset to 0.",
                    evidence=[{"chat_id": resolved, "unread_count": 0}],
                    side_effect=True,
                )
            # Mark all chats seen
            chats = service.store.list_chats(limit=100)
            for c in chats:
                service.store.mark_chat_read(c["chat_id"])
            return ToolResult("success", f"Marked all {len(chats)} Instagram chats as seen.", side_effect=True)

        return ToolResult("failed", f"Unknown Instagram action '{action}'.")

    except Exception as e:
        logger.error(f"Instagram action failed: {e}", exc_info=True)
        return ToolResult("failed", str(e))


TOOL = {
    "name": "instagram",
    "description": (
        "Manage Zaya's Instagram Business messaging integration, chat simulation, and contact profiles. "
        "Allows checking webhook status, listing inbox conversations, simulating full chat screens with past conversation "
        "history, emotional context, and live seen/unseen state, updating relationship profiles, toggling auto-reply modes, "
        "and sending direct replies to Instagram users."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": [
                    "status",
                    "start",
                    "stop",
                    "send",
                    "inbox",
                    "conversation",
                    "set_mode",
                    "simulate_chat",
                    "simulate_all",
                    "contact_profile",
                    "update_contact",
                    "mark_seen",
                ],
                "description": "Operation to perform.",
            },
            "chat": {
                "type": "STRING",
                "description": "Instagram user ID (IGSID), username (e.g. '@xan.pra'), saved name, or alias.",
            },
            "message": {
                "type": "STRING",
                "description": "Message text to send.",
            },
            "mode": {
                "type": "STRING",
                "enum": ["auto", "manual", "paused"],
                "description": "Chat automation mode: 'auto' for AI auto-reply, 'manual' for owner only, 'paused' to halt replies.",
            },
            "limit": {
                "type": "INTEGER",
                "description": "Number of conversations or messages to retrieve or simulate (default: 50).",
            },
            "mark_seen": {
                "type": "BOOLEAN",
                "description": "Whether to mark the conversation as seen during simulation (default: false).",
            },
            "relationship": {
                "type": "STRING",
                "description": "Relationship type or preset: 'friend', 'collaborator', 'client', 'community', 'family'.",
            },
            "emotional_tone": {
                "type": "STRING",
                "description": "Desired emotional tone (e.g. 'informal banter', 'supportive', 'respectful technical').",
            },
            "notes": {
                "type": "STRING",
                "description": "Memory notes, interests, or context about the contact.",
            },
            "saved_name": {
                "type": "STRING",
                "description": "Owner's personal friendly or saved name for this contact.",
            },
            "aliases": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Nicknames, handle variants, or aliases for this contact.",
            },
        },
        "required": ["action"],
    },
    "handler": instagram,
}

"""Zaya tool action for managing Instagram business messaging.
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
    """Owner tool to inspect Instagram inbox, send messages, change auto-reply modes, and check webhook status."""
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
                return ToolResult("failed", "Both 'chat' (user IGSID) and 'message' are required to send an Instagram DM.")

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
                return ToolResult("failed", "'chat' (user IGSID) is required to view conversation history.")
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

        return ToolResult("failed", f"Unknown Instagram action '{action}'.")

    except Exception as e:
        logger.error(f"Instagram action failed: {e}", exc_info=True)
        return ToolResult("failed", str(e))


TOOL = {
    "name": "instagram",
    "description": (
        "Manage Zaya's Instagram Business messaging integration. "
        "Allows checking webhook status, listing conversations/inbox, retrieving chat history, "
        "sending direct replies to Instagram users (IGSIDs), toggling auto-reply modes, and starting/stopping the webhook server."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["status", "start", "stop", "send", "inbox", "conversation", "set_mode"],
                "description": "Operation to perform.",
            },
            "chat": {
                "type": "STRING",
                "description": "Instagram user ID (IGSID) or chat identifier.",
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
                "description": "Number of conversations or messages to retrieve (default: 15).",
            },
        },
        "required": ["action"],
    },
    "handler": instagram,
}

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
            unseen = st.get("unseen_chats_count", 0)
            unseen_msgs = st.get("total_unread_messages", 0)
            unreplied = st.get("seen_unreplied_count", 0)
            prefix = f"Instagram Service: {'Active' if st['service_active'] else 'Inactive'}. "
            if unseen_msgs > 0 and unreplied > 0:
                summary = (
                    f"{prefix}You have {unseen_msgs} unread message(s) across {unseen} chat(s). "
                    f"You also have {unreplied} chat(s) that you have already seen manually that are still awaiting a reply."
                )
            elif unseen_msgs > 0:
                summary = f"{prefix}You have {unseen_msgs} unread message(s) across {unseen} chat(s)."
            elif unreplied > 0:
                summary = (
                    f"{prefix}0 unread messages. However, you have {unreplied} chat(s) "
                    f"that you have already seen manually that are still awaiting a reply."
                )
            else:
                summary = f"{prefix}0 unread messages. All Instagram conversations are caught up."
            return ToolResult("success", summary, st)

        if action in {"unread", "unseen"}:
            limit = int(parameters.get("limit") or 20)
            unseen_chats = service.store.get_unseen_chats(limit=limit)
            unreplied_chats = service.store.get_seen_unreplied_chats(limit=limit)
            unseen_msgs = sum(c.get("unread_count", 0) for c in unseen_chats)
            if not unseen_chats and unreplied_chats:
                summary = (
                    f"0 truly unread messages on Instagram. However, you have {len(unreplied_chats)} chat(s) "
                    f"with messages already seen manually that haven't been replied to yet."
                )
            elif unseen_chats and unreplied_chats:
                summary = (
                    f"{len(unseen_chats)} chat(s) with truly unread messages ({unseen_msgs} unread) on Instagram. "
                    f"You also have {len(unreplied_chats)} chat(s) seen manually awaiting reply."
                )
            elif unseen_chats:
                summary = f"{len(unseen_chats)} chat(s) with truly unread messages ({unseen_msgs} unread) on Instagram."
            else:
                summary = "No unread messages found on Instagram. All incoming messages have either been seen or replied to."
            return ToolResult(
                "success",
                summary,
                {"unseen_chats": unseen_chats, "seen_unreplied_chats": unreplied_chats},
            )

        if action in {"seen", "unreplied", "awaiting_reply"}:
            limit = int(parameters.get("limit") or 20)
            unreplied_chats = service.store.get_seen_unreplied_chats(limit=limit)
            summary = (
                f"Found {len(unreplied_chats)} Instagram chat(s) already seen manually that are awaiting reply."
            )
            return ToolResult("success", summary, {"chats": unreplied_chats})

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

            clean_handle = chat_id.lstrip("@").strip().lower()
            if clean_handle in {"sajancodes", "sajan", "sajanrai", "me", "owner", "myself"}:
                return ToolResult(
                    "failed",
                    f"Cannot send Instagram message to '{chat_id}': that is Sajan's own account. To message another person on Instagram, provide their username or open Instagram in Brave.",
                )

            # Check if chat_id can be resolved to a known Instagram Business contact ID (IGSID)
            resolved_id = service.store.resolve_contact(chat_id)
            if not resolved_id and not chat_id.isdigit():
                return ToolResult(
                    "failed",
                    f"Instagram Business Graph API cannot message public username '@{clean_handle}' directly: Meta requires an Instagram-Scoped ID (IGSID) from a user who has previously messaged your business page. "
                    f"To message @{clean_handle}, open Instagram in Brave using browser_control(action='go_to', url='https://instagram.com/{clean_handle}/', browser='brave') and send the message via desktop_control.",
                )

            res = service.send(chat_id, text)
            if res.get("success"):
                return ToolResult(
                    "success",
                    f"Sent message to Instagram user {chat_id}.",
                    res,
                    side_effect=True,
                )

            err_msg = str(res.get("error", ""))
            if "Param recipient[id] must be a valid ID string" in err_msg or res.get("code") == 100:
                return ToolResult(
                    "failed",
                    f"Instagram Graph API rejected recipient '{chat_id}' (IGSID required). Meta Graph API cannot message users who haven't messaged your business account first. "
                    f"To message @{clean_handle}, open Instagram in Brave using browser_control(action='go_to', url='https://instagram.com/{clean_handle}/', browser='brave') and interact via desktop_control.",
                    res,
                )

            return ToolResult(
                "failed",
                f"Failed to send Instagram DM: {err_msg}",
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
            chat_target = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            if chat_target and chat_target.lower() not in {"all", "everyone", "*", "everybody", "none"}:
                chat_id = service.store.resolve_contact(chat_target) or chat_target
                service.store.mark_chat_read(chat_id)
                try:
                    service.client.send_action(chat_id, "mark_seen")
                except Exception:
                    pass
                return ToolResult(
                    "success",
                    f"Marked Instagram chat '{chat_target}' as seen. Unread count reset to 0; future queries will only track messages arriving afterwards.",
                    evidence=[{"chat_id": chat_id, "unread_count": 0}],
                    side_effect=True,
                )
            if not chat_target:
                return ToolResult(
                    "failed",
                    "Specify which chat to mark as seen, or pass chat='all' to mark every chat seen.",
                )
            # Mark ALL chats as seen (explicit mass token only)
            updated_count = service.store.mark_all_read()
            return ToolResult(
                "success",
                f"All {updated_count} Instagram chats marked as seen. Historical unread backlog cleared; future queries will only report new messages arriving afterwards.",
                {"updated_chats": updated_count, "unread_count": 0},
                side_effect=True,
            )

        return ToolResult("failed", f"Unknown Instagram action '{action}'.")

    except Exception as e:
        logger.error(f"Instagram action failed: {e}", exc_info=True)
        return ToolResult("failed", str(e))


TOOL = {
    "name": "instagram",
    "description": (
        "Manage Zaya's Instagram Business messaging integration, inbox queries, chat simulation, and contact profiles via Meta Graph API. "
        "Allows checking webhook status, listing inbox conversations, simulating full chat screens with past conversation "
        "history, emotional context, and live seen/unseen state, updating relationship profiles, toggling auto-reply modes, "
        "and sending direct replies to users who have previously messaged your account. "
        "IMPORTANT: Meta Graph API can only message existing contacts who have an IGSID (Instagram-Scoped ID) and have messaged your business page first. "
        "It CANNOT search public Instagram, visit profiles, or message new uncontacted users. "
        "For general Instagram web actions ('open Instagram', 'find @user', send message to a new user), use browser_control to open https://instagram.com in Brave and use desktop_control (Vercel agent-desktop) to navigate and type. "
        "To check genuinely UNREAD messages arriving after being marked seen, use action='unread' or action='unseen'. "
        "To check messages already seen manually on Instagram that are still awaiting reply, use action='seen' or action='unreplied'. "
        "To mark all chats as seen so future queries only track messages arriving afterwards, use action='mark_seen' with chat='all'."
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
                    "unread",
                    "unseen",
                    "seen",
                    "unreplied",
                    "set_mode",
                    "simulate_chat",
                    "simulate_all",
                    "contact_profile",
                    "update_contact",
                    "mark_seen",
                    "mark_read",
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

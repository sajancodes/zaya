"""Zaya tool action for managing TikTok messaging, comments, and chat simulation.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from core.execution_policy import require_owner
from core.tool_result import ToolResult
from services.tiktok.service import get_service

logger = logging.getLogger("zaya.actions.tiktok")


def tiktok(parameters: Dict[str, Any], player=None, **_kwargs) -> ToolResult:
    """Owner tool to inspect TikTok inbox, comments, send messages, change auto-reply modes, and simulate chats."""
    require_owner()
    service = get_service()
    action = str(parameters.get("action") or "status").lower().strip()

    try:
        if action == "status":
            st = service.status()
            unseen = st.get("unseen_chats_count", 0)
            unseen_msgs = st.get("total_unread_messages", 0)
            unreplied = st.get("seen_unreplied_count", 0)
            prefix = f"TikTok Service: {'Active' if st['service_active'] else 'Inactive'}. "
            if unseen_msgs > 0 and unreplied > 0:
                summary = (
                    f"{prefix}You have {unseen_msgs} unread message(s) across {unseen} chat(s). "
                    f"You also have {unreplied} chat(s) seen manually awaiting reply."
                )
            elif unseen_msgs > 0:
                summary = f"{prefix}You have {unseen_msgs} unread message(s) across {unseen} chat(s)."
            elif unreplied > 0:
                summary = (
                    f"{prefix}0 unread messages. However, you have {unreplied} chat(s) "
                    f"seen manually that are awaiting a reply."
                )
            else:
                summary = f"{prefix}All TikTok conversations are caught up."
            return ToolResult("success", summary, st)

        if action in {"unread", "unseen"}:
            limit = int(parameters.get("limit") or 20)
            unseen_chats = service.store.get_unseen_chats(limit=limit)
            unreplied_chats = service.store.get_seen_unreplied_chats(limit=limit)
            unseen_msgs = sum(c.get("unread_count", 0) for c in unseen_chats)
            if not unseen_chats and unreplied_chats:
                summary = (
                    f"0 unread messages on TikTok. However, you have {len(unreplied_chats)} chat(s) "
                    f"seen manually awaiting reply."
                )
            elif unseen_chats:
                summary = f"{len(unseen_chats)} chat(s) with unread messages ({unseen_msgs} unread) on TikTok."
            else:
                summary = "No unread messages found on TikTok."
            return ToolResult(
                "success",
                summary,
                {"unseen_chats": unseen_chats, "seen_unreplied_chats": unreplied_chats},
            )

        if action == "start":
            service.start()
            st = service.status()
            return ToolResult(
                "success",
                f"Started TikTok service. Listening on port {st['webhook_port']} at {st['webhook_path']}.",
                st,
                side_effect=True,
            )

        if action == "stop":
            service.close()
            return ToolResult("success", "Stopped TikTok service and webhook listener.", side_effect=True)

        if action == "send":
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            text = str(parameters.get("message") or parameters.get("text") or "").strip()
            if not chat_id or not text:
                return ToolResult("failed", "Both 'chat' (user open_id or @username) and 'message' are required to send a TikTok DM.")

            res = service.send_dm(chat_id, text)
            if res.get("success"):
                return ToolResult(
                    "success",
                    f"Sent message to TikTok user {chat_id}.",
                    res,
                    side_effect=True,
                )
            return ToolResult("failed", f"Failed to send TikTok DM: {res.get('error')}", res)

        if action in {"reply_comment", "comment_reply"}:
            comment_id = str(parameters.get("comment_id") or "").strip()
            video_id = str(parameters.get("video_id") or "").strip()
            text = str(parameters.get("message") or parameters.get("text") or "").strip()
            if not comment_id or not text:
                return ToolResult("failed", "'comment_id' and 'message' are required to reply to a TikTok comment.")

            res = service.reply_comment(comment_id=comment_id, video_id=video_id, text=text)
            if res.get("success"):
                return ToolResult("success", f"Replied to TikTok comment {comment_id}.", res, side_effect=True)
            return ToolResult("failed", f"Failed to reply to comment: {res.get('error')}", res)

        if action in {"comments", "recent_comments"}:
            video_id = str(parameters.get("video_id") or "").strip() or None
            limit = int(parameters.get("limit") or 20)
            comments = service.store.get_recent_comments(video_id=video_id, limit=limit)
            return ToolResult("success", f"Found {len(comments)} comment(s).", {"comments": comments})

        if action in {"inbox", "chats", "recent"}:
            limit = int(parameters.get("limit") or 15)
            chats = service.list_chats(limit=limit)
            summary = f"Found {len(chats)} TikTok conversation(s)."
            return ToolResult("success", summary, {"chats": chats})

        if action in {"conversation", "history", "messages"}:
            chat_id = str(parameters.get("chat") or parameters.get("recipient_id") or "").strip()
            if not chat_id:
                return ToolResult("failed", "'chat' (user open_id or @username) is required.")
            limit = int(parameters.get("limit") or 20)
            history = service.get_conversation(chat_id, limit=limit)
            return ToolResult("success", f"Found {len(history)} message(s) in conversation.", {"messages": history})

        if action in {"read", "mark_read"}:
            chat_id = str(parameters.get("chat") or "").strip()
            if not chat_id:
                return ToolResult("failed", "'chat' is required to mark conversation as read.")
            service.store.mark_chat_read(chat_id)
            return ToolResult("success", f"Marked TikTok conversation {chat_id} as read.", side_effect=True)

        if action in {"mode", "set_mode"}:
            chat_id = str(parameters.get("chat") or "").strip()
            mode = str(parameters.get("mode") or "auto").lower().strip()
            if not chat_id:
                return ToolResult("failed", "'chat' is required to set auto-reply mode.")
            ok = service.store.set_chat_mode(chat_id, mode)
            if ok:
                return ToolResult("success", f"Set TikTok chat {chat_id} mode to '{mode}'.", side_effect=True)
            return ToolResult("failed", f"Invalid mode '{mode}'. Allowed modes: auto, manual, paused.")

        if action in {"auth_url", "connect_url"}:
            redirect_uri = str(parameters.get("redirect_uri") or f"https://{service.config.ngrok_domain}/auth/tiktok/callback")
            scopes = str(parameters.get("scopes") or "")
            url = service.client.get_authorization_url(redirect_uri=redirect_uri, scopes=scopes or None)
            return ToolResult("success", f"Generated TikTok Authorization URL: {url}", {"auth_url": url})

        if action in {"simulate", "sim"}:
            sim_type = str(parameters.get("type") or "message").lower()
            if sim_type == "comment":
                video_id = str(parameters.get("video_id") or "v_sim_001")
                text = str(parameters.get("text") or parameters.get("message") or "Loving this project! 🔥")
                username = str(parameters.get("username") or "tiktok_fan")
                res = service.simulator.simulate_incoming_comment(video_id=video_id, text=text, username=username)
                return ToolResult("success", f"Simulated incoming comment from @{username}.", res, side_effect=True)
            else:
                user = str(parameters.get("chat") or parameters.get("user") or "sim_user_001")
                text = str(parameters.get("text") or parameters.get("message") or "Hey Zaya, is Sajan available for a collab?")
                username = str(parameters.get("username") or "creator_friend")
                res = service.simulator.simulate_incoming_message(identifier=user, text=text, username=username)
                return ToolResult("success", f"Simulated incoming DM from {user}.", res, side_effect=True)

        return ToolResult("failed", f"Unknown TikTok action: '{action}'.")

    except Exception as e:
        logger.error(f"Error executing TikTok tool action: {e}", exc_info=True)
        return ToolResult("failed", f"TikTok action error: {str(e)}")

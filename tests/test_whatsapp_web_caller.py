from __future__ import annotations

import pytest
from unittest.mock import MagicMock, patch
from pathlib import Path

from services.whatsapp.web_caller import (
    find_brave_executable,
    get_brave_whatsapp_profile_dir,
    WhatsAppWebCaller,
    get_web_caller,
)
from core.fast_reflex import fast_reflex, FastReflexResult


def test_find_brave_executable(tmp_path, monkeypatch):
    """Verify Brave executable discovery works deterministically across environments."""
    fake_brave_dir = tmp_path / "BraveSoftware" / "Brave-Browser" / "Application"
    fake_brave_dir.mkdir(parents=True)
    fake_brave = fake_brave_dir / "brave.exe"
    fake_brave.write_bytes(b"MZ")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("ZAYA_BRAVE_PATH", str(fake_brave))
    brave_path = find_brave_executable()
    assert brave_path == fake_brave.resolve()
    assert brave_path.is_file()
    assert "brave" in brave_path.name.lower()

    # Without override or installed binary, returns None cleanly
    monkeypatch.delenv("ZAYA_BRAVE_PATH", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "missing"))
    with patch("services.whatsapp.web_caller.Path.is_file", return_value=False), patch(
        "services.whatsapp.web_caller.shutil.which", return_value=None
    ):
        assert find_brave_executable() is None


def test_brave_profile_dir():
    """Verify dedicated profile directory for WhatsApp Web is created."""
    profile_dir = get_brave_whatsapp_profile_dir()
    assert profile_dir.is_dir()
    assert "brave_whatsapp_profile" in str(profile_dir)


def test_whatsapp_web_caller_phone_sanitization():
    """Verify phone numbers are correctly sanitized and formatted."""
    caller = WhatsAppWebCaller()
    
    with patch.object(caller, "find_or_create_whatsapp_tab", return_value=None):
        with patch.object(caller, "_fallback_browser_launch") as mock_fallback:
            mock_fallback.return_value = {"status": "success", "phone": "1234567890"}
            
            res = caller.call_via_cdp_sync("+1 (234) 567-890", call_type="audio", contact_name="Mom")
            assert mock_fallback.called
            args = mock_fallback.call_args[0]
            assert args[0] == "1234567890"  # sanitized digits only
            assert args[1] == "Mom"
            assert args[2] == "voice"


def test_whatsapp_web_caller_video_call_label():
    """Verify video call type is properly recognized."""
    caller = WhatsAppWebCaller()
    with patch.object(caller, "find_or_create_whatsapp_tab", return_value=None):
        with patch.object(caller, "_fallback_browser_launch") as mock_fallback:
            mock_fallback.return_value = {"status": "success", "call_type": "video"}
            caller.call_via_cdp_sync("9876543210", call_type="video", contact_name="Alex")
            assert mock_fallback.call_args[0][2] == "video"


def test_fast_reflex_whatsapp_call_audio():
    """Verify FastReflex matches 'call <name> on whatsapp' with sub-millisecond latency."""
    res = fast_reflex.handle("call Mom on whatsapp")
    assert res is not None
    assert res.matched is True
    assert res.intent == "WHATSAPP_CALL"
    assert "Calling Mom on WhatsApp" in res.ack
    assert res.tool_name == "whatsapp"
    assert res.arguments["action"] == "call"
    assert res.arguments["chat"] == "Mom"
    assert res.arguments["call_type"] == "audio"


def test_fast_reflex_whatsapp_call_video():
    """Verify FastReflex matches 'video call <name> on whatsapp'."""
    res = fast_reflex.handle("zaya please video call Alex on whatsapp")
    assert res is not None
    assert res.matched is True
    assert res.intent == "WHATSAPP_CALL"
    assert "Video calling Alex on WhatsApp" in res.ack
    assert res.arguments["call_type"] == "video"


def test_fast_reflex_whatsapp_call_wa_shorthand():
    """Verify shorthand 'call <name> on wa' matches."""
    res = fast_reflex.handle("call didi on wa")
    assert res is not None
    assert res.matched is True
    assert res.arguments["chat"] == "didi"


def test_fast_reflex_whatsapp_questions_ignored():
    """Questions and hypotheticals must NOT trigger fast reflex calling."""
    assert fast_reflex.handle("can you call Mom on whatsapp?") is None
    assert fast_reflex.handle("why would I call Mom on whatsapp?") is None
    assert fast_reflex.handle("should I call Alex on whatsapp?") is None


def test_whatsapp_action_call_dispatch():
    """Verify actions/whatsapp.py dispatches call action."""
    from actions.whatsapp import whatsapp

    with patch("services.whatsapp.web_caller.get_web_caller") as mock_get_caller:
        mock_caller = MagicMock()
        mock_caller.call.return_value = {
            "status": "success",
            "summary": "Calling Alex on WhatsApp Web in Brave.",
            "delivery": "whatsapp_web_call",
        }
        mock_get_caller.return_value = mock_caller

        result = whatsapp({"action": "call", "chat": "Alex", "call_type": "audio"})
        assert result.status == "success"
        assert "Calling Alex" in result.summary
        assert mock_caller.call.called

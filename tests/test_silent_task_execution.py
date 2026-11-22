import pytest
from types import SimpleNamespace
from google.genai import types

from main import ZayaLive


def test_silent_action_tool_classification():
    # Tools that must execute silently on success
    assert ZayaLive._is_silent_action_tool("open_app", {"app_name": "Brave"}, "success", "Opened Brave.") is True
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "go_to", "url": "https://www.instagram.com"}, "unverified", "Opened in brave: https://www.instagram.com") is True
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "open", "url": "https://google.com"}, "unverified", "Opened in brave") is True
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "new_tab"}, "success", "Opened new tab") is True
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "close_tab"}, "success", "Closed tab") is True
    assert ZayaLive._is_silent_action_tool("computer_settings", {"action": "type_text", "value": "hello how can I help you."}, "success", "Typed: hello how can I help you.") is True
    assert ZayaLive._is_silent_action_tool("computer_settings", {"action": "volume", "value": "50"}, "success", "Volume set to 50%") is True
    assert ZayaLive._is_silent_action_tool("computer_settings", {"action": "dark_mode"}, "success", "Dark mode toggled") is True
    assert ZayaLive._is_silent_action_tool("computer_control", {"action": "smart_type", "text": "hello"}, "success", "Typed hello") is True
    assert ZayaLive._is_silent_action_tool("computer_control", {"action": "click"}, "success", "Clicked") is True
    assert ZayaLive._is_silent_action_tool("terminate_app", {"app": "notepad"}, "success", "Closed notepad") is True
    assert ZayaLive._is_silent_action_tool("runtime_logs", {"action": "show"}, "success", "Opened log terminal") is True
    assert ZayaLive._is_silent_action_tool("video_player", {"action": "play"}, "success", "Playing video") is True
    assert ZayaLive._is_silent_action_tool("avatar_expression", {"emotion": "neutral"}, "success", "Face updated") is True

    # Informational tools that should NOT be silent (they speak answers)
    assert ZayaLive._is_silent_action_tool("web_search", {"query": "python"}, "success", "Found 5 results") is False
    assert ZayaLive._is_silent_action_tool("weather_report", {"location": "London"}, "success", "Rainy, 12C") is False
    assert ZayaLive._is_silent_action_tool("screen_process", {}, "success", "Screen analyzed") is False
    assert ZayaLive._is_silent_action_tool("deep_research", {}, "success", "Research complete") is False

    # Failures must NOT be silent so the error can be reported
    assert ZayaLive._is_silent_action_tool("open_app", {"app_name": "FakeApp"}, "failed", "Could not confirm that FakeApp launched.") is False
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "go_to"}, "failed", "Network error") is False
    assert ZayaLive._is_silent_action_tool("open_app", {"app_name": "FakeApp"}, "unverified", "Could not confirm that FakeApp launched.") is False


def test_silent_task_batch_evaluation():
    dummy_live = SimpleNamespace()
    dummy_live._is_silent_action_tool = ZayaLive._is_silent_action_tool
    dummy_live._is_silent_task_batch = ZayaLive._is_silent_task_batch.__get__(dummy_live, ZayaLive)

    # 1. Opening Brave browser: "I open Brave browser."
    call1 = types.FunctionCall(name="open_app", id="c1", args={"app_name": "Brave"})
    resp1 = types.FunctionResponse(name="open_app", id="c1", response={"result": {"status": "success", "summary": "Opened Brave."}})
    assert dummy_live._is_silent_task_batch([call1], [resp1], "I open Brave browser.") is True

    # 2. Opening Instagram: "Open instagram.com."
    call2 = types.FunctionCall(name="browser_control", id="c2", args={"url": "https://www.instagram.com", "action": "go_to", "browser": "brave"})
    resp2 = types.FunctionResponse(name="browser_control", id="c2", response={"result": {"status": "unverified", "summary": "Opened in brave: https://www.instagram.com"}})
    assert dummy_live._is_silent_task_batch([call2], [resp2], "Open instagram.com.") is True

    # 3. Typing text: "I said type hello how can I help you." (contains "how", but is a typing action!)
    call3a = types.FunctionCall(name="avatar_expression", id="c3a", args={"emotion": "neutral"})
    resp3a = types.FunctionResponse(name="avatar_expression", id="c3a", response={"result": {"status": "success", "summary": "Emotion neutral"}})
    call3b = types.FunctionCall(name="computer_settings", id="c3b", args={"action": "type_text", "value": "hello how can I help you."})
    resp3b = types.FunctionResponse(name="computer_settings", id="c3b", response={"result": {"status": "success", "summary": "Typed: hello how can I help you."}})
    assert dummy_live._is_silent_task_batch([call3a, call3b], [resp3a, resp3b], "I said type hello how can I help you.") is True

    # 4. Opening logs: "Open your logs."
    call4 = types.FunctionCall(name="runtime_logs", id="c4", args={"action": "show"})
    resp4 = types.FunctionResponse(name="runtime_logs", id="c4", response={"result": {"status": "success", "summary": "Opened the read-only Zaya log terminal."}})
    assert dummy_live._is_silent_task_batch([call4], [resp4], "Open your logs.") is True

    # 5. Question / explicit request to speak aloud: "Open instagram and tell me who messaged me"
    assert dummy_live._is_silent_task_batch([call2], [resp2], "Open instagram and tell me who messaged me") is False

    # 6. Informational tool: web_search
    call6 = types.FunctionCall(name="web_search", id="c6", args={"query": "python"})
    resp6 = types.FunctionResponse(name="web_search", id="c6", response={"result": {"status": "success", "summary": "Search results"}})
    assert dummy_live._is_silent_task_batch([call6], [resp6], "Search for python tutorials") is False

    # 7. Failed action: open_app failed
    resp_failed = types.FunctionResponse(name="open_app", id="c1", response={"result": {"status": "failed", "summary": "Could not confirm that FakeApp launched."}})
    assert dummy_live._is_silent_task_batch([call1], [resp_failed], "Open fakeapp") is False


def test_prompt_rules_contain_silent_directives():
    from pathlib import Path
    prompt_text = (Path(__file__).parent.parent / "core" / "prompt.txt").read_text(encoding="utf-8")

    # Verify that the old instruction encouraging speech after task execution was removed
    assert 'Say "Consider it handled, sir" only after the work is handled.' not in prompt_text

    # Verify that the new explicit silent directives are present
    assert "[SILENT TASK EXECUTION — STRICT NO SPEECH AFTER DOING TASKS]" in prompt_text
    assert "DO NOT speak after completing the task" in prompt_text or "DO NOT SPEAK AFTER COMPLETING THE TASK" in prompt_text
    assert "Brave browser is open" in prompt_text
    assert "I have opened Instagram" in prompt_text
    assert "I have typed that into the active window" in prompt_text

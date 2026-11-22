import pytest
from types import SimpleNamespace
from google.genai import types

from main import ZayaLive, _clean_transcript, _is_meta_transcript


def test_meta_transcript_filtering():
    # Meta comments, partial comment chunks, and no-speech tokens must be detected and cleaned to empty string
    meta_cases = [
        "<!-- No speech output required -->",
        "<!--No speech output required-->",
        "<!-- No speech needed -->",
        "<!-- No speech",
        "output required -->",
        "-->",
        "<!--",
        "<!-- silent -->",
        "<no speech>",
        "[no speech output]",
        "No speech output required.",
        "No speech required",
        "output required",
        "speech required",
        "silent",
        "no response needed",
        "",
        "   ",
    ]
    for case in meta_cases:
        assert _is_meta_transcript(case) is True, f"Failed for case: {case}"
        assert _clean_transcript(case) == "", f"Cleaned was not empty for case: {case}"

    # Real spoken text must NOT be detected as meta, and must be preserved
    real_cases = [
        "Pull completed: main branch is up to date, sir.",
        "Changes pushed to main branch, sir.",
        "Yes, sir, I can see the chhut folder on your desktop.",
        "At your service, sir.",
        "Sir, browser_control encountered an error.",
    ]
    for case in real_cases:
        assert _is_meta_transcript(case) is False, f"Real text falsely flagged as meta: {case}"
        assert _clean_transcript(case) == case, f"Real text was altered: {case}"


def test_silent_vs_status_task_classification():
    # Category A: Silent instant UI tasks
    assert ZayaLive._is_silent_action_tool("open_app", {"app_name": "Brave"}, "success", "Opened Brave.") is True
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "go_to", "url": "https://www.instagram.com"}, "unverified", "Opened in brave: https://www.instagram.com") is True
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "open", "url": "https://google.com"}, "unverified", "Opened in brave") is True
    assert ZayaLive._is_silent_action_tool("computer_settings", {"action": "type_text", "value": "hello how can I help you."}, "success", "Typed: hello how can I help you.") is True
    assert ZayaLive._is_silent_action_tool("computer_settings", {"action": "volume", "value": "50"}, "success", "Volume set to 50%") is True
    assert ZayaLive._is_silent_action_tool("computer_control", {"action": "smart_type", "text": "hello"}, "success", "Typed hello") is True
    assert ZayaLive._is_silent_action_tool("runtime_logs", {"action": "show"}, "success", "Opened log terminal") is True
    assert ZayaLive._is_silent_action_tool("video_player", {"action": "play"}, "success", "Playing video") is True
    assert ZayaLive._is_silent_action_tool("avatar_expression", {"emotion": "neutral"}, "success", "Face updated") is True
    assert ZayaLive._is_silent_action_tool("display_content", {"action": "show", "title": "Contacts"}, "success", "Displayed content") is True
    assert ZayaLive._is_silent_action_tool("whatsapp", {"action": "start_auto"}, "success", "WhatsApp auto is on") is True
    assert ZayaLive._is_silent_action_tool("whatsapp", {"action": "stop_auto"}, "success", "WhatsApp auto is off") is True
    assert ZayaLive._is_silent_action_tool("whatsapp", {"action": "contacts"}, "success", "Found 83 contacts") is False

    # Category B: Complex & long tasks that REQUIRE speech / status reporting
    assert ZayaLive._is_silent_action_tool("git_control", {"action": "pull"}, "success", "Updating e5e33a9..367023e") is False
    assert ZayaLive._is_silent_action_tool("git_control", {"action": "push"}, "success", "Remote branch matches local HEAD.") is False
    assert ZayaLive._is_silent_action_tool("git_control", {"action": "commit"}, "success", "Committed") is False
    assert ZayaLive._is_silent_action_tool("terminal_exec", {"command": "dir"}, "success", "Exit code 0") is False
    assert ZayaLive._is_silent_action_tool("coding_job", {"action": "start"}, "success", "Started") is False
    assert ZayaLive._is_silent_action_tool("file_controller", {"action": "list"}, "success", "Contents of Desktop") is False
    assert ZayaLive._is_silent_action_tool("web_search", {"query": "python"}, "success", "Found 5 results") is False
    assert ZayaLive._is_silent_action_tool("weather_report", {"location": "London"}, "success", "Rainy, 12C") is False
    assert ZayaLive._is_silent_action_tool("screen_process", {}, "success", "Screen analyzed") is False

    # Failures across ANY tool must NOT be silent so the error can be reported
    assert ZayaLive._is_silent_action_tool("open_app", {"app_name": "FakeApp"}, "failed", "Could not confirm that FakeApp launched.") is False
    assert ZayaLive._is_silent_action_tool("browser_control", {"action": "go_to"}, "failed", "Network error") is False


def test_silent_task_batch_evaluation():
    dummy_live = SimpleNamespace()
    dummy_live._is_silent_action_tool = ZayaLive._is_silent_action_tool
    dummy_live._is_silent_task_batch = ZayaLive._is_silent_task_batch.__get__(dummy_live, ZayaLive)

    # 1. Opening Brave browser: "I open Brave browser." -> SILENT
    call1 = types.FunctionCall(name="open_app", id="c1", args={"app_name": "Brave"})
    resp1 = types.FunctionResponse(name="open_app", id="c1", response={"result": {"status": "success", "summary": "Opened Brave."}})
    assert dummy_live._is_silent_task_batch([call1], [resp1], "I open Brave browser.") is True

    # 2. Opening Instagram: "Open instagram.com." -> SILENT
    call2 = types.FunctionCall(name="browser_control", id="c2", args={"url": "https://www.instagram.com", "action": "go_to", "browser": "brave"})
    resp2 = types.FunctionResponse(name="browser_control", id="c2", response={"result": {"status": "unverified", "summary": "Opened in brave: https://www.instagram.com"}})
    assert dummy_live._is_silent_task_batch([call2], [resp2], "Open instagram.com.") is True

    # 3. Typing text: "I said type hello how can I help you." -> SILENT
    call3a = types.FunctionCall(name="avatar_expression", id="c3a", args={"emotion": "neutral"})
    resp3a = types.FunctionResponse(name="avatar_expression", id="c3a", response={"result": {"status": "success", "summary": "Emotion neutral"}})
    call3b = types.FunctionCall(name="computer_settings", id="c3b", args={"action": "type_text", "value": "hello how can I help you."})
    resp3b = types.FunctionResponse(name="computer_settings", id="c3b", response={"result": {"status": "success", "summary": "Typed: hello how can I help you."}})
    assert dummy_live._is_silent_task_batch([call3a, call3b], [resp3a, resp3b], "I said type hello how can I help you.") is True

    # 4. Opening logs: "When your logs" -> SILENT
    call4 = types.FunctionCall(name="runtime_logs", id="c4", args={"action": "show"})
    resp4 = types.FunctionResponse(name="runtime_logs", id="c4", response={"result": {"status": "success", "summary": "Opened the read-only Zaya log terminal."}})
    assert dummy_live._is_silent_task_batch([call4], [resp4], "When your logs") is True

    # 5. Git pull: "Okay, pull all the changes." -> MUST NOT BE SILENT (status report required!)
    call_git_pull = types.FunctionCall(name="git_control", id="c_pull", args={"action": "pull", "path": "C:/Users/ab429/Desktop/chhut/"})
    resp_git_pull = types.FunctionResponse(name="git_control", id="c_pull", response={"result": {"status": "success", "summary": "Command completed."}})
    assert dummy_live._is_silent_task_batch([call_git_pull], [resp_git_pull], "Okay, pull all the changes.") is False

    # 6. Git push: "Okay, now push everything again." -> MUST NOT BE SILENT (status report required!)
    call_git_push = types.FunctionCall(name="git_control", id="c_push", args={"action": "push", "path": "C:/Users/ab429/Desktop/chhut/"})
    resp_git_push = types.FunctionResponse(name="git_control", id="c_push", response={"result": {"status": "success", "summary": "Remote branch matches local HEAD."}})
    assert dummy_live._is_silent_task_batch([call_git_push], [resp_git_push], "Okay, now push everything again.") is False


def test_prompt_rules_contain_differentiated_policy():
    from pathlib import Path
    prompt_text = (Path(__file__).parent.parent / "core" / "prompt.txt").read_text(encoding="utf-8")

    # Policy heading
    assert "[TASK COMPLETION & VOICE POLICY — WHEN TO SPEAK VS WHEN TO REMAIN SILENT]" in prompt_text

    # Silent tasks section
    assert "SILENT TASKS" in prompt_text
    assert "Brave browser is open" in prompt_text
    assert "I have opened Instagram" in prompt_text
    assert "NEVER emit meta-comments" in prompt_text

    # Complex tasks section with Git operations
    assert "COMPLEX & LONG TASKS THAT REQUIRE SPOKEN STATUS" in prompt_text
    assert "Git operations" in prompt_text
    assert "Pull: State what happened" in prompt_text
    assert "Push: State what happened" in prompt_text

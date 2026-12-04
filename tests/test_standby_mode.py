"""Comprehensive tests for Zaya's robust standby mode."""
import time
import pytest
from unittest.mock import MagicMock, patch

from core.standby import (
    is_standby,
    enter_standby,
    exit_standby,
    check_wake_word,
    get_standby_info,
    register_standby_callbacks,
    reset_standby_for_tests,
)
from core.fast_reflex import fast_reflex
from actions.computer_settings import computer_settings, TOOL as COMPUTER_SETTINGS_TOOL
from core.mission_supervisor import MissionSupervisor, Mission
from core.task_runtime import TaskRuntime, Task


@pytest.fixture(autouse=True)
def cleanup_standby():
    reset_standby_for_tests()
    yield
    reset_standby_for_tests()


def test_standby_lifecycle_and_idempotency():
    assert not is_standby()

    # Enter standby
    entered = enter_standby(reason="test activation")
    assert entered is True
    assert is_standby() is True

    info = get_standby_info()
    assert info["active"] is True
    assert info["reason"] == "test activation"
    assert info["activated_at"] > 0

    # Entering again while active is idempotent
    assert enter_standby() is False
    assert is_standby() is True

    # Exit standby
    exited = exit_standby(reason="wake word detected")
    assert exited is True
    assert is_standby() is False

    # Exiting again while inactive is idempotent
    assert exit_standby() is False
    assert is_standby() is False


def test_standby_callbacks():
    enter_calls = []
    exit_calls = []

    register_standby_callbacks(
        on_enter=lambda r: enter_calls.append(r),
        on_exit=lambda r: exit_calls.append(r),
    )

    enter_standby("manual_test")
    assert enter_calls == ["manual_test"]
    assert exit_calls == []

    exit_standby("wake_test")
    assert enter_calls == ["manual_test"]
    assert exit_calls == ["wake_test"]


def test_check_wake_word_matching():
    # Positive matches
    assert check_wake_word("Zaya") is True
    assert check_wake_word("zaya") is True
    assert check_wake_word("hey zaya") is True
    assert check_wake_word("Hey Zaya, what time is it?") is True
    assert check_wake_word("wake up zaya") is True
    assert check_wake_word("zaya wake up") is True
    assert check_wake_word("hello zaya") is True
    assert check_wake_word("ok zaya") is True

    # Negative matches (should NOT match)
    assert check_wake_word("hey jarvis") is False
    assert check_wake_word("what is the weather today") is False
    assert check_wake_word("open brave browser") is False
    assert check_wake_word("play some music") is False
    assert check_wake_word("turn off the screen") is False
    assert check_wake_word("") is False
    assert check_wake_word("zayam") is False  # Word boundary check
    assert check_wake_word("I was talking about Zaya") is False
    assert check_wake_word("Zaya is a helpful assistant") is False


def test_fast_reflex_matches_standby_mode():
    phrases = [
        "enter standby mode",
        "go to standby",
        "standby mode",
        "activate standby mode",
        "standby immediately",
        "enter standby mode immediately",
    ]
    for phrase in phrases:
        intent, score = fast_reflex.match(phrase)
        assert intent == "STANDBY_MODE", f"Failed for phrase: {phrase}"
        assert score >= 0.85

    # Execution of STANDBY_MODE reflex intent produces empty ack (silent)
    res = fast_reflex.execute_intent("STANDBY_MODE")
    assert res.matched is True
    assert res.ack == ""  # Strict requirement: remain completely silent
    assert is_standby() is True


def test_computer_settings_tool_standby_action():
    assert "standby" in COMPUTER_SETTINGS_TOOL["description"]
    
    res = computer_settings({"action": "standby"})
    assert "Standby mode activated" in res
    assert is_standby() is True


def test_cancel_active_missions_on_standby():
    supervisor = MissionSupervisor(store_path=":memory:")
    
    # Create mock active and completed missions
    m1 = Mission(id="m-active-1", goal="Download file", status="running")
    m2 = Mission(id="m-active-2", goal="Update system", status="planning")
    m3 = Mission(id="m-done", goal="Checked health", status="completed")
    
    supervisor._missions["m-active-1"] = m1
    supervisor._missions["m-active-2"] = m2
    supervisor._missions["m-done"] = m3
    
    cancelled_count = supervisor.cancel_active_missions()
    assert cancelled_count == 2
    assert supervisor._missions["m-active-1"].status == "cancelled"
    assert supervisor._missions["m-active-2"].status == "cancelled"
    assert supervisor._missions["m-done"].status == "completed"


def test_task_runtime_cancellation_on_standby():
    runtime = TaskRuntime(path=":memory:")
    t1 = runtime.create("Active background task")
    runtime.transition(t1.id, "executing")

    assert runtime.get(t1.id).state == "executing"

    # Entering standby cancels queued/executing tasks
    with patch("core.task_runtime.get_runtime", return_value=runtime):
        enter_standby(reason="test")
        assert runtime.get(t1.id).state == "cancelled"
        assert "standby mode" in runtime.get(t1.id).error

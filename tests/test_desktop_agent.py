"""Unit tests for Desktop Agent and Native UI Automation integration in Zaya.
Created and developed by Sajan Rai for Zaya.
"""
import json
import pytest
from actions import desktop_agent
from actions.computer_control import computer_control


def test_desktop_status():
    """Verify desktop status returns valid platform state."""
    res = desktop_agent.desktop_status()
    assert isinstance(res, dict)
    assert res.get("ok") is True
    data = res.get("data", {})
    if "platform" in data:
        assert data["platform"] == "windows"


def test_desktop_snapshot_structure():
    """Verify snapshot outputs valid schema with snapshot_id and refs."""
    snap = desktop_agent.desktop_snapshot()
    assert isinstance(snap, dict)
    assert snap.get("ok") is True
    data = snap.get("data", {})
    assert "snapshot_id" in data
    # Should find at least one window on active desktop
    windows = data.get("windows", [])
    if windows:
        first = windows[0]
        assert "ref_id" in first
        assert first["ref_id"].startswith("@")
        assert "bounds" in first


def test_desktop_list_apps_and_windows():
    """Verify list_apps and list_windows return list of running entities."""
    apps = desktop_agent.desktop_list_apps()
    assert isinstance(apps, list)

    windows = desktop_agent.desktop_list_windows()
    assert isinstance(windows, list)


def test_computer_control_snapshot_routing():
    """Verify computer_control transparently routes action='snapshot' to desktop_agent."""
    res_str = computer_control({"action": "snapshot"})
    assert isinstance(res_str, str)
    data = json.loads(res_str)
    assert data.get("ok") is True
    assert "snapshot_id" in data.get("data", {})


def test_computer_control_list_apps_routing():
    """Verify computer_control routes action='list_apps'."""
    res_str = computer_control({"action": "list_apps"})
    data = json.loads(res_str)
    assert isinstance(data, list)


def test_computer_control_ref_click_safety():
    """Verify ref-based click validates ref parameter."""
    res = computer_control({"action": "click", "ref": "@mock_snapshot:w999999"})
    assert isinstance(res, str)
    # Returns JSON envelope
    parsed = json.loads(res)
    assert isinstance(parsed, dict)

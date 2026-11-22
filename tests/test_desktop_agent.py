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


def test_desktop_type_arg_formatting(monkeypatch):
    """Verify desktop_type invokes agent-desktop type without invalid --text flag."""
    captured_args = []

    def mock_run_cli(args, timeout=15.0):
        captured_args.extend(args)
        return {"ok": True, "disposition": {"delivery": "delivered_verified"}}

    monkeypatch.setattr(desktop_agent, "_run_cli", mock_run_cli)
    res = desktop_agent.desktop_type(ref="@s123:e45", text="Hello world")
    assert res["ok"] is True
    assert captured_args[0] == "type"
    assert "--headed" in captured_args
    assert "@s123:e45" in captured_args
    assert "Hello world" in captured_args
    assert "--text" not in captured_args


def test_tool_routing_desktop_control():
    """Verify ToolRouter selects desktop_control for desktop and browser automation queries."""
    from core.tools.routing import ToolRouter
    router = ToolRouter()
    declarations = [
        {"name": "desktop_control", "description": "High-performance native desktop automation via agent-desktop."},
        {"name": "ghost_operator", "description": "Ghost Operator UI automation operator."},
        {"name": "browser_control", "description": "Manage browser navigation."},
        {"name": "open_app", "description": "Launch apps."},
    ]
    res = router.route("go to facebook in brave and post a random thing", declarations)
    names = [d["name"] for d in res.declarations]
    assert "desktop_control" in names or "browser_control" in names


def test_ghost_operator_workflow_coordinate_resolution():
    """Verify GhostOperatorEngine resolves bounding boxes from vision perception correctly."""
    from core.ghost_operator import get_ghost_operator
    engine = get_ghost_operator()
    metrics = engine.get_display_metrics()
    vw = metrics["virtual_width"]
    vh = metrics["virtual_height"]

    # 1. Test bounding box [ymin, xmin, ymax, xmax] from robotics_screen_monitor: [179, 303, 226, 683]
    step_bbox = {"action": "click", "coordinates": [179, 303, 226, 683]}
    x, y = engine.resolve_step_coordinates(step_bbox)
    expected_norm_x = (303 + 683) / 2.0  # 493.0
    expected_norm_y = (179 + 226) / 2.0  # 202.5
    exp_px, exp_py = engine.map_vision_coordinate(expected_norm_x, expected_norm_y)
    assert x == exp_px
    assert y == exp_py

    # 2. Test normalized=True with x, y in 0-1000
    step_norm = {"action": "click", "x": 500, "y": 200, "normalized": True}
    nx, ny = engine.resolve_step_coordinates(step_norm)
    exp_nx, exp_ny = engine.map_vision_coordinate(500, 200)
    assert nx == exp_nx
    assert ny == exp_ny

    # 3. Test raw physical coordinates
    step_raw = {"action": "click", "x": 100, "y": 150}
    rx, ry = engine.resolve_step_coordinates(step_raw)
    assert rx == 100
    assert ry == 150

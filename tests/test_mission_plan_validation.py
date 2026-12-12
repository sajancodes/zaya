"""Mission plan-time scope validation rejects unauthorized plans before spawn."""
import pytest

from core.execution_policy import TRUST_LOCAL_OWNER, with_trust
from core.mission_supervisor import MissionSupervisor


def _step(tool, params):
    return {"id": 1, "description": "x", "tool": tool, "parameters": params,
            "status": "pending", "result": "", "error": ""}


@pytest.mark.parametrize("goal,steps", [
    ("read the runtime logs", [_step("terminate_app", {})]),
    ("write a file", [_step("file_controller", {"action": "delete"})]),
    ("read the runtime logs", [_step("evil_tool", {})]),
])
def test_start_mission_rejects_out_of_scope_plan_at_plan_time(tmp_path, monkeypatch, goal, steps):
    sup = MissionSupervisor(tmp_path / "missions.json")
    monkeypatch.setattr(sup, "plan_mission", lambda g: (steps, []))
    spawned = []
    monkeypatch.setattr(sup, "_spawn_worker", lambda *a: spawned.append(a))
    with with_trust(TRUST_LOCAL_OWNER):
        with pytest.raises(ValueError, match="Planner produced an unauthorized step"):
            sup.start_mission(goal)
    assert sup._missions == {}
    assert spawned == []


def test_start_mission_accepts_in_scope_plan(tmp_path, monkeypatch):
    sup = MissionSupervisor(tmp_path / "missions.json")
    monkeypatch.setattr(sup, "plan_mission",
                        lambda g: ([_step("file_controller", {"action": "write", "path": "x.txt"})], []))
    spawned = []
    monkeypatch.setattr(sup, "_spawn_worker", lambda *a: spawned.append(a))
    with with_trust(TRUST_LOCAL_OWNER):
        m = sup.start_mission("write a file")
    assert m.status == "running"
    assert m.id in sup._missions
    assert spawned

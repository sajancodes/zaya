from types import SimpleNamespace

import pytest

from core.mission_supervisor import Mission, MissionSupervisor
from core.task_runtime import TaskRuntime
from core.tool_result import ToolResult


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    runtime = TaskRuntime(tmp_path / "runtime.db")
    monkeypatch.setattr("core.task_runtime._runtime", runtime)
    monkeypatch.setattr("core.operator.audit.write", lambda *args: None)
    yield runtime
    runtime.close()


def test_restart_after_operator_success_does_not_repeat_write(tmp_path, runtime, monkeypatch):
    path = tmp_path / "missions.json"
    target = tmp_path / "result.txt"

    def write_file(params):
        with target.open("a") as stream:
            stream.write("once")
        return ToolResult("success", "Saved", side_effect=True)

    from actions.runtime_status import runtime_status
    registry = SimpleNamespace(_actions={
        "file_controller": SimpleNamespace(handler=write_file, parameters={}),
        "runtime_status": SimpleNamespace(handler=runtime_status, parameters={}),
    })
    monkeypatch.setattr("core.action_loader.get_action_registry", lambda: registry)
    supervisor = MissionSupervisor(path)
    mission = Mission("job", "write a file then inspect runtime", status="running",
                      steps=[dict(id=1, tool="file_controller", parameters={"action": "write"}, status="pending"),
                             dict(id=2, tool="runtime_status", parameters={}, status="pending")],
                      checks=[f"file exists: {target}"])
    supervisor._missions[mission.id] = mission
    step = mission.steps[0]
    assert supervisor._checkpoint_step(mission, step)
    result, _ = supervisor._execute_step_via_operator(
        step["tool"], step["parameters"], mission.goal, mission.trust_level, step["request_id"])
    assert result.status == "success"
    # Restart between the operator commit and the mission journal update.
    restarted = MissionSupervisor(path)
    monkeypatch.setattr(restarted, "_spawn_worker", restarted._run_mission_worker)
    assert restarted.recover_interrupted() == 1
    assert restarted.get_mission("job").status == "completed"
    assert MissionSupervisor(path).recover_interrupted() == 0
    assert target.read_text() == "once"


def test_unknown_write_cannot_skip_ahead(tmp_path, runtime):
    path = tmp_path / "missions.json"
    supervisor = MissionSupervisor(path)
    mission = Mission("job", "write a file", status="running", steps=[
        dict(id=1, tool="file_controller", status="running"),
        dict(id=2, tool="runtime_status", status="pending")])
    supervisor._missions["job"] = mission
    assert supervisor._save()
    restarted = MissionSupervisor(path)
    assert restarted.recover_interrupted() == 0
    assert restarted.continue_mission("job").status == "failed"
    assert restarted.get_mission("job").steps[1]["status"] == "pending"


def test_checkpoint_failure_stops_dispatch(tmp_path, monkeypatch):
    supervisor = MissionSupervisor(tmp_path / "missions.json")
    mission = Mission("job", "write a file", status="running",
                      steps=[dict(id=1, tool="file_controller", status="pending")])
    supervisor._missions["job"] = mission
    monkeypatch.setattr(supervisor, "_save", lambda: False)
    monkeypatch.setattr(supervisor, "_execute_step_via_operator", lambda *args: pytest.fail("dispatched"))
    supervisor.execute_step_sync("job")
    assert mission.status == "paused"


def test_recovered_read_cannot_plan_new_actions(tmp_path, runtime, monkeypatch):
    path = tmp_path / "missions.json"
    supervisor = MissionSupervisor(path)
    mission = Mission("job", "inspect runtime", status="running",
                      steps=[dict(id=1, tool="runtime_status", status="running", parameters={})])
    supervisor._missions["job"] = mission
    assert supervisor._save()
    restarted = MissionSupervisor(path)
    monkeypatch.setattr(restarted, "_spawn_worker", restarted._run_mission_worker)
    monkeypatch.setattr(restarted, "_review_followup", lambda *args: pytest.fail("replanned"))
    assert restarted.recover_interrupted() == 1
    assert restarted.get_mission("job").status == "completed_unverified", restarted.get_mission("job").error


def test_pause_during_action_preserves_completion_across_restart(tmp_path, monkeypatch):
    path = tmp_path / "missions.json"
    supervisor = MissionSupervisor(path)
    mission = Mission("job", "inspect runtime", status="running", steps=[
        dict(id=1, tool="runtime_status", status="pending", parameters={}),
        dict(id=2, tool="runtime_status", status="pending", parameters={}),
    ])
    supervisor._missions["job"] = mission

    def run(*args):
        assert supervisor.pause_mission("job").status == "success"
        return ToolResult("success", "Recorded"), False

    monkeypatch.setattr(supervisor, "_execute_step_via_operator", run)
    supervisor.execute_step_sync("job")
    restarted = MissionSupervisor(path)
    assert restarted.recover_interrupted() == 0
    saved = restarted.get_mission("job")
    assert saved.status == "paused"
    assert [step["status"] for step in saved.steps] == ["completed", "pending"]
    monkeypatch.setattr(restarted, "_spawn_worker", lambda *args: None)
    assert restarted.continue_mission("job").status == "success"
    assert saved.status == "running"
    assert saved.steps[0]["status"] == "completed"

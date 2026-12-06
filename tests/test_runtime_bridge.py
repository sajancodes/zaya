from __future__ import annotations

from core.executive_brain import ExecutiveBrain, ExecutiveRequest
from core.proactive_and_verify import ProactiveScorer
from core.runtime_bridge import ZayaRuntimeBridge
from core.skills_registry import SkillEvolutionStore
from core.world_state import WorldStateService
from memory.unified_memory import UnifiedMemoryService
from services.messaging import MessagingCoordinator


def test_runtime_bridge_bootstrap_and_owner_execution(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.config_manager.get_automatic_memory_enabled", lambda: True)
    mem = UnifiedMemoryService(tmp_path / "mem.db")
    msg = MessagingCoordinator(tmp_path / "msg.db")
    pro = ProactiveScorer(tmp_path / "pro.db")
    sk = SkillEvolutionStore(tmp_path / "skills.db")
    ws = WorldStateService()
    eb = ExecutiveBrain(
        db_path=tmp_path / "exec.db",
        world_state=ws,
        memory_service=mem,
        system2_fn=lambda t, ctx: f"ok:{t}|mem={bool(ctx['memory_context'])}",
    )
    bridge = ZayaRuntimeBridge(
        memory=mem,
        world_state=ws,
        messaging=msg,
        proactive=pro,
        skills=sk,
        executive=eb,
    )
    try:
        info = bridge.bootstrap()
        assert "messaging_recovered" in info
        assert "executive_recovered" in info

        # Unauthenticated call fails closed
        assert bridge.executive.handle(ExecutiveRequest("r_unauth", "hello")).status == "denied"

        assert bridge.capture_owner_turn("I ate a sandwich yesterday.", "local_owner")
        r1 = bridge.executive.handle(
            ExecutiveRequest("r1", "I ate a sandwich yesterday."),
            auth_token=bridge.owner_token,
        )
        assert r1.status == "completed"
        r2 = bridge.executive.handle(
            ExecutiveRequest("r2", "What did I eat yesterday?"),
            auth_token=bridge.owner_token,
        )
        assert "mem=True" in r2.response
    finally:
        bridge.close()
        mem.close()
        msg.close()


def test_runtime_bridge_default_executive_backends_and_verifier(tmp_path, monkeypatch):
    mem = UnifiedMemoryService(tmp_path / "mem2.db")
    msg = MessagingCoordinator(tmp_path / "msg2.db")
    pro = ProactiveScorer(tmp_path / "pro2.db")
    sk = SkillEvolutionStore(tmp_path / "skills2.db")
    ws = WorldStateService()
    bridge = ZayaRuntimeBridge(memory=mem, world_state=ws, messaging=msg, proactive=pro,
                               skills=sk, executive_db_path=tmp_path / "exec2.db")
    try:
        monkeypatch.setattr("core.gemini.text", lambda prompt, **kwargs: "Contextual answer")
        reply = bridge.executive.handle(ExecutiveRequest("normal", "Why do apps use memory?"), auth_token=bridge.owner_token)
        assert (reply.status, reply.response, reply.verified) == ("completed", "Contextual answer", False)

        clock = bridge.executive.handle(ExecutiveRequest("clock", "What time is it?"), auth_token=bridge.owner_token)
        assert clock.status == "completed" and clock.verified and clock.verification_evidence == "local_clock_reading"

        # The standby reflex uses an observed postcondition.
        r_standby = bridge.executive.handle(
            ExecutiveRequest("rt1", "enter standby mode"),
            auth_token=bridge.owner_token,
        )
        assert r_standby.status == "completed"
        assert r_standby.verified is True
        from core.standby import exit_standby
        exit_standby("test cleanup")

        # Missing postcondition file fails verification
        r_missing_file = bridge.executive.handle(
            ExecutiveRequest("rf1", "enter standby mode", metadata={"postcondition_file": {"path": str(tmp_path / "nope.txt")}}),
            auth_token=bridge.owner_token,
        )
        assert r_missing_file.status == "verification_failed"
        assert r_missing_file.verified is False
        exit_standby("test cleanup")

        # System 3 mission starts via MissionSupervisor.start_mission and is NOT falsely marked completed
        class FakeMission:
            id = "m-123"
            status = "running"
        monkeypatch.setattr("core.mission_supervisor.get_supervisor", lambda: type("Sup", (), {"start_mission": lambda self, g, **kw: FakeMission()})())
        r_m = bridge.executive.handle(
            ExecutiveRequest("rm1", "build and deploy the new service with unit tests"),
            auth_token=bridge.owner_token,
        )
        assert r_m.status == "running"
        assert r_m.verified is False
    finally:
        bridge.close()
        mem.close()
        msg.close()



def test_bridge_capture_requires_opt_in_and_authenticated_input(tmp_path, monkeypatch):
    memory = UnifiedMemoryService(tmp_path / "private.db")
    bridge = ZayaRuntimeBridge(memory=memory, executive_db_path=tmp_path / "exec.db",
                               messaging=MessagingCoordinator(tmp_path / "msg.db"),
                               skills=SkillEvolutionStore(tmp_path / "skills.db"),
                               proactive=ProactiveScorer(tmp_path / "pro.db"))
    try:
        get_enabled = "memory.config_manager.get_automatic_memory_enabled"
        monkeypatch.setattr(get_enabled, lambda: False)
        assert bridge.capture_owner_turn("I visited Kathmandu yesterday.", "local_owner") == []
        monkeypatch.setattr(get_enabled, lambda: True)
        assert bridge.capture_owner_turn("I visited Kathmandu yesterday.", "external_message") == []
        assert bridge.capture_owner_turn("I visited Kathmandu yesterday.", "local_owner")
        assert not bridge.owner_memory_context("Where did I visit yesterday?", "external_message")
        assert "Kathmandu" in bridge.owner_memory_context("Where did I visit yesterday?", "local_owner")
    finally:
        bridge.close()

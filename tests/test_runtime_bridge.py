from __future__ import annotations

from core.executive_brain import ExecutiveBrain, ExecutiveRequest
from core.proactive_and_verify import ProactiveScorer
from core.runtime_bridge import ZayaRuntimeBridge
from core.skills_registry import SkillEvolutionStore
from core.world_state import WorldStateService
from memory.unified_memory import UnifiedMemoryService
from services.messaging import MessagingCoordinator


def test_runtime_bridge_bootstrap_and_owner_execution(tmp_path):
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

        # Authenticated owner token learns and recalls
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
    bridge = ZayaRuntimeBridge(memory=mem, world_state=ws, messaging=msg, proactive=pro, skills=sk)
    bridge.executive.close()
    bridge.executive = ExecutiveBrain(
        db_path=tmp_path / "exec2.db",
        world_state=ws,
        memory_service=mem,
        reflex_match_fn=bridge.executive.reflex_match_fn,
        reflex_fn=bridge.executive.reflex_fn,
        system2_fn=bridge.executive.system2_fn,
        system3_fn=bridge.executive.system3_fn,
        verifier_fn=bridge.executive.verifier_fn,
    )
    bridge.executive.register_session(
        bridge.owner_token,
        __import__("core.executive_brain", fromlist=["AuthenticatedPrincipal"]).AuthenticatedPrincipal(
            principal_id="local_owner",
            trust_level="local_owner",
            granted_permissions=("audio.control", "memory.write", "messaging.manage", "tools.local"),
        ),
    )
    try:
        # System 1 reflex executes without AttributeError on req.tier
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
        monkeypatch.setattr("core.mission_supervisor.get_supervisor", lambda: type("Sup", (), {"start_mission": lambda self, g: FakeMission()})())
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

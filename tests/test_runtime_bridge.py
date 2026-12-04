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

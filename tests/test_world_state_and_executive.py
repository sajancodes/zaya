from __future__ import annotations

from core.execution_policy import TRUST_EXTERNAL_MESSAGE, TRUST_LOCAL_OWNER
from core.executive_brain import ExecutiveBrain, ExecutiveRequest, IntelligenceTier
from core.world_state import WorldStateService
from memory.unified_memory import UnifiedMemoryService


def test_world_state_freshness_and_live_metrics():
    now = [100.0]
    ws = WorldStateService(clock=lambda: now[0])
    ws.update("active_app", "VS Code", source="window_tracker", ttl_seconds=10.0)
    assert ws.get("active_app").value == "VS Code"

    now[0] = 115.0
    assert ws.get("active_app") is None
    assert ws.get("active_app", allow_stale=True).value == "VS Code"

    metrics = ws.get_live_system_metrics()
    assert "cpu_percent" in metrics or "error" in metrics


def test_executive_brain_three_tier_routing_and_trust_enforcement():
    ws = WorldStateService()
    mem = UnifiedMemoryService(":memory:")
    try:
        brain = ExecutiveBrain(
            world_state=ws,
            memory_service=mem,
            reflex_fn=lambda t: "Volume muted." if t.lower() == "mute" else None,
            system2_fn=lambda t, ctx: f"S2:{t}|mem={bool(ctx['memory_context'])}",
            system3_fn=lambda t, ctx: (f"S3:{t}", True),
        )

        # External untrusted source is denied outside the LLM
        denied = brain.handle(ExecutiveRequest("r_ext", "mute", trust_level=TRUST_EXTERNAL_MESSAGE))
        assert denied.status == "denied"

        # System 1 reflex
        r1 = brain.handle(ExecutiveRequest("r1", "mute"))
        assert r1.tier == IntelligenceTier.SYSTEM_1
        assert r1.response == "Volume muted."
        assert r1.verified is True

        # Duplicate request_id returns cached result without re-executing
        r1_dup = brain.handle(ExecutiveRequest("r1", "mute"))
        assert r1_dup.response == "Volume muted."

        # System 2 learns and recalls
        r2 = brain.handle(ExecutiveRequest("r2", "I ate a sandwich yesterday."))
        assert r2.tier == IntelligenceTier.SYSTEM_2
        r2b = brain.handle(ExecutiveRequest("r2b", "What did I eat yesterday?"))
        assert "mem=True" in r2b.response

        # System 3 mission
        r3 = brain.handle(ExecutiveRequest("r3", "Refactor the authentication module and run tests."))
        assert r3.tier == IntelligenceTier.SYSTEM_3
        assert r3.verified is True
    finally:
        mem.close()

from __future__ import annotations

from core.execution_policy import (
    TRUST_EXTERNAL_MESSAGE,
    TRUST_LOCAL_OWNER,
    TRUST_UNKNOWN,
    get_trust,
)
from core.executive_brain import ExecutiveBrain, ExecutiveRequest, IntelligenceTier
from core.world_state import WorldStateService
from memory.unified_memory import UnifiedMemoryService


def test_world_state_freshness_and_live_metrics():
    now = [100.0]
    ws = WorldStateService(clock=lambda: now[0], max_observations=16, trusted_sources={"window_tracker", "psutil_live", "private_cam"})
    mutable = {"title": "main.py"}
    ws.update("active_app", mutable, source="window_tracker", ttl_seconds=10.0)
    mutable["title"] = "mutated_externally"
    assert ws.get("active_app").value == {"title": "main.py"}

    # Untrusted source rejected
    assert ws.update("active_app", "hacked", source="untrusted_plugin") is None

    # Sensitive observation excluded from ordinary snapshot
    ws.update("screen.password_field", "secret", source="private_cam", sensitivity="sensitive", ttl_seconds=10.0)
    snap = ws.snapshot(max_chars=60)
    assert "screen.password_field" not in snap["observations"]
    assert len(snap["summary"]) <= 60

    now[0] = 115.0
    assert ws.get("active_app") is None
    assert ws.get("active_app", allow_stale=True).value == {"title": "main.py"}

    metrics = ws.get_live_system_metrics()
    assert "cpu_percent" in metrics or "error" in metrics


def test_executive_fail_closed_auth_per_tool_permissions_and_cache_isolation(tmp_path):
    db = tmp_path / "exec.db"
    mem = UnifiedMemoryService(":memory:")
    calls = {"reflex_exec": 0, "s2": 0}
    try:
        def _reflex(text: str):
            assert get_trust() == TRUST_LOCAL_OWNER
            if text == "mute":
                calls["reflex_exec"] += 1
                return "Volume muted."
            return None

        brain = ExecutiveBrain(
            db_path=db,
            memory_service=mem,
            reflex_fn=_reflex,
            system2_fn=lambda t, ctx: (calls.__setitem__("s2", calls["s2"] + 1) or f"S2:{t}"),
        )

        # 1. Default ExecutiveRequest is untrusted and denied
        default_req = ExecutiveRequest("r0", "mute")
        assert default_req.trust_level == TRUST_UNKNOWN
        assert brain.handle(default_req).status == "denied"
        assert calls["reflex_exec"] == 0

        # 2. External contact with forged metadata is denied
        forged = ExecutiveRequest(
            "r_ext",
            "mute",
            principal_id="ext_user",
            trust_level=TRUST_EXTERNAL_MESSAGE,
            metadata={"trust_level": TRUST_LOCAL_OWNER},
        )
        assert brain.handle(forged).status == "denied"

        # 3. Owner without required tool permission is denied
        no_perm = ExecutiveRequest(
            "r_perm",
            "mute",
            principal_id="owner_sajan",
            trust_level=TRUST_LOCAL_OWNER,
            required_permissions=("audio.control",),
            granted_permissions=(),
        )
        assert brain.handle(no_perm).status == "denied"

        # 4. Authorized owner succeeds; unverified reflex is NOT falsely marked verified=True
        ok_req = ExecutiveRequest(
            "r1",
            "mute",
            principal_id="owner_sajan",
            trust_level=TRUST_LOCAL_OWNER,
            required_permissions=("audio.control",),
            granted_permissions=("audio.control",),
        )
        prev_trust = get_trust()
        r1 = brain.handle(ok_req)
        assert r1.status == "completed"
        assert r1.tier == IntelligenceTier.SYSTEM_1
        assert r1.verified is False
        assert calls["reflex_exec"] == 1
        assert get_trust() == prev_trust  # trust_context reset

        # 5. Another principal reusing r1 cannot read cached owner response
        attacker_req = ExecutiveRequest("r1", "mute", principal_id="other", trust_level=TRUST_EXTERNAL_MESSAGE)
        assert attacker_req.request_id == "r1"
        assert brain.handle(attacker_req).status == "denied"

        # 6. Complex mission is NOT silently downgraded when system3_fn is missing
        complex_req = ExecutiveRequest(
            "r_s3",
            "Refactor the authentication module and run tests.",
            principal_id="owner_sajan",
            trust_level=TRUST_LOCAL_OWNER,
        )
        r_s3 = brain.handle(complex_req)
        assert r_s3.status == "failed"
        assert r_s3.error == "system3_backend_unavailable"
        assert calls["s2"] == 0
        brain.close()

        # 7. Idempotency survives restart
        brain2 = ExecutiveBrain(db_path=db, reflex_fn=_reflex)
        r1_after_restart = brain2.handle(ok_req)
        assert r1_after_restart.response == "Volume muted."
        assert calls["reflex_exec"] == 1  # not re-executed!
        brain2.close()
    finally:
        mem.close()


def test_executive_callback_exception_and_cancellation():
    brain = ExecutiveBrain(system2_fn=lambda t, ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    res = brain.handle(
        ExecutiveRequest("r_err", "hello", principal_id="owner_sajan", trust_level=TRUST_LOCAL_OWNER)
    )
    assert res.status == "failed"
    assert "boom" in (res.error or "")

    brain.cancel("r_cancel")
    res_c = brain.handle(
        ExecutiveRequest("r_cancel", "hello", principal_id="owner_sajan", trust_level=TRUST_LOCAL_OWNER)
    )
    assert res_c.status == "cancelled"
    brain.close()

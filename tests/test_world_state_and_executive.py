from __future__ import annotations

from core.execution_policy import (
    TRUST_EXTERNAL_MESSAGE,
    TRUST_LOCAL_OWNER,
    TRUST_UNKNOWN,
    get_trust,
)
from core.executive_brain import (
    AuthenticatedPrincipal,
    ExecutiveBrain,
    ExecutiveRequest,
    IntelligenceTier,
)
from core.world_state import WorldStateService
from memory.unified_memory import UnifiedMemoryService


def test_world_state_freshness_and_live_metrics():
    now = [100.0]
    ws = WorldStateService(clock=lambda: now[0], max_observations=16, trusted_sources={"window_tracker", "psutil_live", "private_cam"})
    mutable = {"title": "main.py"}
    ws.update("active_app", mutable, source="window_tracker", ttl_seconds=10.0)
    mutable["title"] = "mutated_externally"
    assert ws.get("active_app").value == {"title": "main.py"}

    assert ws.update("active_app", "hacked", source="untrusted_plugin") is None

    ws.update("screen.password_field", "secret", source="private_cam", sensitivity="sensitive", ttl_seconds=10.0)
    snap = ws.snapshot(max_chars=60)
    assert "screen.password_field" not in snap["observations"]
    assert len(snap["summary"]) <= 60

    now[0] = 115.0
    assert ws.get("active_app") is None
    assert ws.get("active_app", allow_stale=True).value == {"title": "main.py"}

    metrics = ws.get_live_system_metrics()
    assert "cpu_percent" in metrics or "error" in metrics


def test_executive_fail_closed_session_auth_atomic_claims_and_verifier(tmp_path):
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
        brain.register_session(
            "tok_owner",
            AuthenticatedPrincipal("owner_sajan", TRUST_LOCAL_OWNER, ("audio.control",)),
        )
        brain.register_session(
            "tok_ext",
            AuthenticatedPrincipal("ext_user", TRUST_EXTERNAL_MESSAGE, ("audio.control",)),
        )

        # 1. Unauthenticated request (forged metadata) is denied
        forged = ExecutiveRequest("r0", "mute", metadata={"trust_level": TRUST_LOCAL_OWNER})
        assert brain.handle(forged).status == "denied"
        assert calls["reflex_exec"] == 0

        # 2. External contact token is denied
        assert brain.handle(ExecutiveRequest("r_ext", "mute"), auth_token="tok_ext").status == "denied"

        # 3. Missing per-tool permission is denied
        no_perm = ExecutiveRequest("r_perm", "mute", required_permissions=("disk.wipe",))
        assert brain.handle(no_perm, auth_token="tok_owner").status == "denied"

        # 4. Authorized owner succeeds; unverified reflex is NOT falsely marked verified=True
        ok_req = ExecutiveRequest("r1", "mute", required_permissions=("audio.control",))
        prev_trust = get_trust()
        r1 = brain.handle(ok_req, auth_token="tok_owner")
        assert r1.status == "completed"
        assert r1.tier == IntelligenceTier.SYSTEM_1
        assert r1.verified is False
        assert calls["reflex_exec"] == 1
        assert get_trust() == prev_trust

        # 5. External caller reusing r1 cannot read cached owner response
        assert brain.handle(ExecutiveRequest("r1", "mute"), auth_token="tok_ext").status == "denied"

        # 6. Principal-scoped cancellation: attacker cannot cancel owner's request!
        brain.cancel("ext_user", "r_owner_only")
        r_owner = brain.handle(ExecutiveRequest("r_owner_only", "hello"), auth_token="tok_owner")
        assert r_owner.status == "completed"
        brain.cancel("owner_sajan", "r_owner_c")
        assert brain.handle(ExecutiveRequest("r_owner_c", "hello"), auth_token="tok_owner").status == "cancelled"

        # 7. Restart idempotency
        brain.close()
        brain2 = ExecutiveBrain(db_path=db, reflex_fn=_reflex)
        brain2.register_session("tok_owner", AuthenticatedPrincipal("owner_sajan", TRUST_LOCAL_OWNER, ("audio.control",)))
        r1_after_restart = brain2.handle(ok_req, auth_token="tok_owner")
        assert r1_after_restart.response == "Volume muted."
        assert calls["reflex_exec"] == 1
        brain2.close()
    finally:
        mem.close()


def test_executive_verifier_failure_marks_verification_failed():
    brain = ExecutiveBrain(
        db_path=":memory:",
        reflex_fn=lambda t: "ok" if t == "ping" else None,
        verifier_fn=lambda req, out: (False, "postcondition_missing"),
    )
    owner = AuthenticatedPrincipal("owner_sajan", TRUST_LOCAL_OWNER, ())
    res = brain.handle(ExecutiveRequest("rv1", "ping"), principal=owner)
    assert res.status == "verification_failed"
    assert res.verified is False
    assert res.error == "postcondition_missing"
    brain.close()


def test_world_state_live_situational_awareness():
    from actions.session_activity import session_activity
    from core.execution_policy import TRUST_LOCAL_OWNER, with_trust
    from core.world_state import get_world_state

    ws = get_world_state()
    live = ws.refresh_live_observations(include_metrics=True)
    assert "foreground" in live
    assert "system_metrics" in live
    snap = ws.snapshot(query="foreground system")
    assert "desktop.foreground" in snap["observations"]
    assert "system.metrics" in snap["observations"]

    with with_trust(TRUST_LOCAL_OWNER):
        res = session_activity({"action": "status"})
    assert res.status == "success"
    assert "live_observations" in res.data
    assert "foreground" in res.data["live_observations"]



def test_conflicting_request_id_is_rejected_and_late_result_never_commits():
    import threading

    release = threading.Event()
    owner = AuthenticatedPrincipal("owner", TRUST_LOCAL_OWNER)
    brain = ExecutiveBrain(db_path=":memory:", system2_fn=lambda text, ctx: (release.wait(1), "late")[1])
    try:
        req = ExecutiveRequest("same", "first diagnosis", deadline_s=0.03)
        result = brain.handle(req, principal=owner)
        assert result.error == "deadline_exceeded"
        conflict = brain.handle(ExecutiveRequest("same", "a different job"), principal=owner)
        assert conflict.error == "idempotency_conflict"
        release.set()
        assert brain.handle(req, principal=owner).error == "deadline_exceeded"
    finally:
        release.set()
        brain.close()


def test_cancellation_signals_running_system2_callback():
    import threading

    started = threading.Event()
    ended = threading.Event()
    def backend(goal, context):
        started.set()
        if context["cancel_event"].wait(1):
            ended.set()
        return "late"

    owner = AuthenticatedPrincipal("owner", TRUST_LOCAL_OWNER)
    brain = ExecutiveBrain(db_path=":memory:", system2_fn=backend)
    result = []
    worker = threading.Thread(target=lambda: result.append(
        brain.handle(ExecutiveRequest("cancel", "Analyze this project"), principal=owner)
    ))
    worker.start()
    try:
        assert started.wait(1)
        brain.cancel("owner", "cancel")
        worker.join(1)
        assert result[0].status == "cancelled"
        assert not result[0].verified and ended.wait(1)
    finally:
        worker.join(2)
        brain.close()

"""Executive deadline finisher: late verified completion settles the claim."""
import time

from core.execution_policy import TRUST_LOCAL_OWNER
from core.executive_brain import AuthenticatedPrincipal, ExecutiveBrain, ExecutiveRequest


def test_deadline_finisher_updates_claim_on_late_verified_completion():
    owner = AuthenticatedPrincipal("owner", TRUST_LOCAL_OWNER)

    def verifier(req, response):
        time.sleep(0.4)
        return True, "verified-evidence"

    brain = ExecutiveBrain(db_path=":memory:", system2_fn=lambda t, c: "real answer", verifier_fn=verifier)
    try:
        req = ExecutiveRequest("latefin", "diagnose it", deadline_s=0.05, metadata={"k": 1})
        first = brain.handle(req, principal=owner)
        assert first.error == "deadline_exceeded"
        settled = None
        for _ in range(60):
            settled = brain.handle(req, principal=owner)
            if settled.status == "completed":
                break
            time.sleep(0.05)
        assert settled.status == "completed"
        assert settled.response == "real answer"
        assert settled.verified
        assert settled.verification_evidence == "verified-evidence"
    finally:
        brain.close()


def test_semaphore_busy_claim_released_for_retry():
    import threading

    owner = AuthenticatedPrincipal("owner", TRUST_LOCAL_OWNER)
    entered = threading.Event()
    release = threading.Event()

    def backend(text, ctx):
        if text == "first":
            entered.set()
            release.wait(10)
        return "done:" + text

    brain = ExecutiveBrain(db_path=":memory:", system2_fn=backend, max_concurrent=1)
    try:
        req1 = ExecutiveRequest("r1", "first", deadline_s=15)
        t = threading.Thread(target=lambda: brain.handle(req1, principal=owner), daemon=True)
        t.start()
        assert entered.wait(5)
        req2 = ExecutiveRequest("r2", "second", deadline_s=15)
        busy = brain.handle(req2, principal=owner)
        assert busy.error == "concurrency_timeout"
        release.set()
        t.join(10)
        assert not t.is_alive()
        retried = brain.handle(req2, principal=owner)
        assert retried.status == "completed"
        assert retried.response == "done:second"
    finally:
        release.set()
        brain.close()

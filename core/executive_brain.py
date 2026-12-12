from __future__ import annotations

import concurrent.futures
import hashlib
import math
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from core.event_bus import bus
from core import audit
from core.execution_policy import (
    TRUST_AUTHENTICATED_REMOTE_OWNER,
    TRUST_LOCAL_OWNER,
    TRUST_UNKNOWN,
    get_trust,
    trust_context,
)
from core.runtime_paths import get_memory_dir
from core.world_state import WorldStateService, get_world_state


class IntelligenceTier(str, Enum):
    SYSTEM_1 = "SYSTEM_1"  # Deterministic local reflex
    SYSTEM_2 = "SYSTEM_2"  # Fast contextual model
    SYSTEM_3 = "SYSTEM_3"  # Deep reasoning / multi-step mission


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Server/ingress-verified identity and permissions (never constructed by untrusted callers)."""

    principal_id: str
    trust_level: str
    granted_permissions: tuple[str, ...] = ()


@dataclass
class ExecutiveRequest:
    request_id: str
    text: str
    source: str = "unauthenticated"
    required_permissions: tuple[str, ...] = ()
    deadline_s: float = 60.0
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def payload_hash(self) -> str:
        raw = json.dumps(
            {
                "text": self.text,
                "source": self.source,
                "required_permissions": sorted(self.required_permissions),
                "metadata": self.metadata, "deadline_s": self.deadline_s,
            },
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass
class ExecutiveResult:
    request_id: str
    tier: IntelligenceTier
    status: str  # completed | denied | cancelled | failed | duplicate_ignored | verification_failed
    response: str
    verified: bool = False
    verification_evidence: str = ""
    error: Optional[str] = None
    elapsed_ms: float = 0.0


@dataclass(frozen=True)
class ExecutiveOutcome:
    response: str
    status: str = "completed"
    evidence: str = ""
    verified: bool = False


_COMPLEX_MISSION_RE = re.compile(
    r"\b(refactor|implement|debug|benchmark|deploy|migrate|investigate|architect|build|create a multi-step|analyze the codebase|(?:start|run) (?:a )?mission)\b",
    re.IGNORECASE,
)

_ALLOWED_TRUST_LEVELS = {TRUST_LOCAL_OWNER, TRUST_AUTHENTICATED_REMOTE_OWNER}


class ExecutiveBrain:
    """Authoritative execution coordinator with server-derived auth, atomic pre-execution
    persistent claims, principal-scoped cancellation, and strict postcondition verification.
    """

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        world_state: Optional[WorldStateService] = None,
        reflex_match_fn: Optional[Callable[[str], Optional[str]]] = None,
        reflex_fn: Optional[Callable[[str], Optional[str]]] = None,
        system2_fn: Optional[Callable[[str, dict[str, Any]], str]] = None,
        system3_fn: Optional[Callable[[str, dict[str, Any]], tuple[str, bool]]] = None,
        verifier_fn: Optional[Callable[[ExecutiveRequest, str], tuple[bool, str]]] = None,
        memory_service: Any = None,
        max_concurrent: int = 4,
    ) -> None:
        if db_path is None:
            db_path = get_memory_dir() / "executive_brain.db"
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.world_state = world_state or get_world_state()
        self.reflex_match_fn = reflex_match_fn
        self.reflex_fn = reflex_fn
        self.system2_fn = system2_fn
        self.system3_fn = system3_fn
        self.verifier_fn = verifier_fn
        self.memory_service = memory_service

        self._lock = threading.RLock()
        self._sem = threading.BoundedSemaphore(max(1, max_concurrent))
        self._cancelled_keys: dict[tuple[str, str], float] = {}
        self._active_requests: dict[tuple[str, str], threading.Event] = {}
        self._closed = False
        self._sessions: dict[str, AuthenticatedPrincipal] = {}

        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS exec_idempotency (
                    principal_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0,
                    verification_evidence TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (principal_id, request_id, payload_hash)
                );
                """
            )
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(exec_idempotency)").fetchall()}
            if "updated_at" not in cols:
                self._conn.execute("ALTER TABLE exec_idempotency ADD COLUMN updated_at REAL NOT NULL DEFAULT 0")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for event in self._active_requests.values():
                event.set()
            self._conn.close()

    def register_session(self, token: str, principal: AuthenticatedPrincipal) -> None:
        """Register an authenticated ingress session token -> principal mapping."""
        with self._lock:
            self._sessions[token] = principal

    def revoke_session(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def resolve_principal(self, *, auth_token: Optional[str] = None) -> AuthenticatedPrincipal:
        """Derive identity and permissions strictly from authenticated session tokens, never ambient or caller fields."""
        if auth_token:
            with self._lock:
                p = self._sessions.get(auth_token)
                if p is not None:
                    return p
        return AuthenticatedPrincipal(principal_id="anonymous", trust_level=TRUST_UNKNOWN, granted_permissions=())

    def cancel(self, principal_id: str, request_id: str) -> None:
        """Signal the matching execution and retain a short pre-start cancellation marker."""
        with self._lock:
            self._prune_cancelled()
            key = principal_id, request_id
            if key in self._active_requests:
                self._active_requests[key].set()
            else:
                self._cancelled_keys[key] = time.monotonic() + 120.0
                if len(self._cancelled_keys) > 512:
                    del self._cancelled_keys[min(self._cancelled_keys, key=self._cancelled_keys.get)]

    def _prune_cancelled(self) -> None:
        now = time.monotonic()
        for key, expiry in list(self._cancelled_keys.items()):
            if expiry <= now:
                del self._cancelled_keys[key]

    def _is_cancelled(self, principal_id: str, request_id: str) -> bool:
        with self._lock:
            self._prune_cancelled()
            key = principal_id, request_id
            event = self._active_requests.get(key)
            return key in self._cancelled_keys or (event is not None and event.is_set())

    def recover_inflight(self, stale_after_s: float = 120.0) -> int:
        """Recover crashed IN_FLIGHT execution claims after restart."""
        cutoff = time.time() - stale_after_s
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE exec_idempotency SET status='failed', error='crashed_inflight_recovered', updated_at=? WHERE status='IN_FLIGHT' AND created_at < ?",
                    (now, cutoff),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _authorize(self, principal: AuthenticatedPrincipal, req: ExecutiveRequest) -> tuple[bool, str]:
        if principal.trust_level not in _ALLOWED_TRUST_LEVELS:
            return False, f"untrusted_principal:{principal.trust_level}"
        if not principal.principal_id or principal.principal_id == "anonymous":
            return False, "missing_authenticated_principal"
        missing = [p for p in req.required_permissions if p not in set(principal.granted_permissions)]
        if missing:
            return False, f"missing_permissions:{','.join(missing)}"
        return True, "authorized"

    def classify_tier(self, text: str, *, has_reflex_match: bool = False) -> IntelligenceTier:
        if has_reflex_match:
            return IntelligenceTier.SYSTEM_1
        if _COMPLEX_MISSION_RE.search(text or "") or len((text or "").split()) > 35:
            return IntelligenceTier.SYSTEM_3
        return IntelligenceTier.SYSTEM_2

    def handle(
        self,
        req: ExecutiveRequest,
        *,
        auth_token: Optional[str] = None,
        principal: Optional[AuthenticatedPrincipal] = None,
    ) -> ExecutiveResult:
        t0 = time.perf_counter()
        resolved = principal if principal is not None else self.resolve_principal(auth_token=auth_token)

        # 1. Authorize BEFORE any cache lookup, reflex matching, or context assembly
        ok, auth_reason = self._authorize(resolved, req)
        if not ok:
            return ExecutiveResult(
                request_id=req.request_id,
                tier=IntelligenceTier.SYSTEM_1,
                status="denied",
                response="Action denied: missing authentication or required permissions.",
                verified=True,
                verification_evidence=auth_reason,
                error=auth_reason,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if self._is_cancelled(resolved.principal_id, req.request_id):
            return ExecutiveResult(
                request_id=req.request_id,
                tier=IntelligenceTier.SYSTEM_1,
                status="cancelled",
                response="",
                verified=False,
                error="cancelled",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if not math.isfinite(req.deadline_s) or req.deadline_s <= 0:
            return ExecutiveResult(req.request_id, IntelligenceTier.SYSTEM_2, "failed", "", error="invalid_deadline")
        idem_key = (resolved.principal_id, req.request_id, req.payload_hash())
        request_key = idem_key[:2]
        now = time.time()

        # 2. Atomic cross-process claim BEFORE any external side effect
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM exec_idempotency WHERE principal_id=? AND request_id=? "
                    "ORDER BY created_at ASC, payload_hash ASC LIMIT 1",
                    request_key,
                ).fetchone()
                if row is not None:
                    self._conn.execute("COMMIT")
                    if row["payload_hash"] != idem_key[2]:
                        return ExecutiveResult(
                            req.request_id, IntelligenceTier(row["tier"]), "conflict",
                            "Request ID was already used for a different operation.",
                            error="idempotency_conflict",
                        )
                    if row["status"] == "IN_FLIGHT":
                        return ExecutiveResult(
                            request_id=req.request_id,
                            tier=IntelligenceTier(row["tier"]),
                            status="duplicate_ignored",
                            response="",
                            verified=False,
                            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        )
                    return ExecutiveResult(
                        request_id=req.request_id,
                        tier=IntelligenceTier(row["tier"]),
                        status=row["status"],
                        response=row["response"],
                        verified=bool(row["verified"]),
                        verification_evidence=row["verification_evidence"],
                        error=row["error"],
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                self._conn.execute(
                    """
                    INSERT INTO exec_idempotency (
                        principal_id, request_id, payload_hash, tier, status,
                        response, verified, verification_evidence, error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'IN_FLIGHT', '', 0, '', NULL, ?, ?)
                    """,
                    (idem_key[0], idem_key[1], idem_key[2], IntelligenceTier.SYSTEM_1.value, now, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        if not self._sem.acquire(blocking=False):
            # Never executed: release the claim so a retry can run it, instead
            # of terminally recording a transient busy failure.
            self._release_claim(idem_key)
            return ExecutiveResult(
                req.request_id, IntelligenceTier.SYSTEM_1, "failed",
                "Execution capacity is currently busy.", error="concurrency_timeout",
            )

        cancelled = threading.Event()
        with self._lock:
            if self._is_cancelled(*request_key):
                cancelled.set()
            self._active_requests[request_key] = cancelled
        future: concurrent.futures.Future = concurrent.futures.Future()
        deadline = t0 + req.deadline_s

        def run():
            token = trust_context.set(resolved.trust_level)
            try:
                if cancelled.is_set() or time.perf_counter() >= deadline:
                    future.set_result(None)
                else:
                    future.set_result(self._run_request(req, cancelled, deadline))
            except Exception as exc:
                future.set_result((IntelligenceTier.SYSTEM_2,
                                   ExecutiveOutcome("Execution could not complete.", "failed", "backend_error")))
                audit.write({"action": "executive.callback_failed", "error_type": type(exc).__name__})
            finally:
                trust_context.reset(token)
                self._sem.release()

        try:
            threading.Thread(target=run, daemon=True, name="ZayaExecutive").start()
        except RuntimeError:
            self._sem.release()
            future.set_result((IntelligenceTier.SYSTEM_2, ExecutiveOutcome("", "failed", "worker_unavailable")))

        try:
            tier = IntelligenceTier.SYSTEM_2
            provisional = False
            while True:
                remaining = deadline - time.perf_counter()
                if cancelled.is_set() or remaining <= 0:
                    status = "cancelled" if cancelled.is_set() else "failed"
                    error = "cancelled" if cancelled.is_set() else "deadline_exceeded"
                    cancelled.set()
                    outcome = ExecutiveOutcome(
                        "Stopped waiting. Any work already dispatched may still be completing.",
                        status, error,
                    )
                    # Attach the finisher unconditionally: it fires immediately
                    # for an already-done future, so a just-completed outcome is
                    # never discarded by poll alignment. The provisional update
                    # below is CAS-guarded (IN_FLIGHT only) so it cannot
                    # overwrite the settled truth. The finisher itself only
                    # settles a *verified* late completion, and never after an
                    # explicit cancel (an unverified or cancelled late result
                    # leaves the provisional outcome standing).
                    provisional = True
                    _explicit_cancel = status == "cancelled"

                    def _settle(done_future, _key=idem_key, _t0=t0, _explicit=_explicit_cancel):
                        if _explicit:
                            return
                        try:
                            settled = done_future.result()
                        except Exception:
                            return
                        if settled is None:
                            return
                        tier_s, outcome_s = settled
                        if outcome_s.status != "completed" or not outcome_s.verified:
                            return
                        try:
                            self._update_claim(_key, ExecutiveResult(
                                req.request_id, tier_s, outcome_s.status, outcome_s.response,
                                outcome_s.verified, outcome_s.evidence,
                                outcome_s.evidence if outcome_s.status not in {"completed", "running"} else None,
                                (time.perf_counter() - _t0) * 1000.0,
                            ))
                        except Exception:
                            pass
                    future.add_done_callback(_settle)
                    break
                try:
                    completed = future.result(timeout=min(remaining, 0.05))
                except concurrent.futures.TimeoutError:
                    continue
                if cancelled.is_set() or time.perf_counter() >= deadline or completed is None:
                    continue
                tier, outcome = completed
                break
            elapsed = (time.perf_counter() - t0) * 1000.0
            return self._update_claim(idem_key, ExecutiveResult(
                req.request_id, tier, outcome.status, outcome.response, outcome.verified,
                outcome.evidence, outcome.evidence if outcome.status not in {"completed", "running"} else None,
                elapsed,
            ), only_inflight=provisional)
        finally:
            with self._lock:
                self._active_requests.pop(request_key, None)

    def _run_request(self, req: ExecutiveRequest, cancelled: threading.Event, deadline: float):
        matched = self.reflex_match_fn(req.text) if self.reflex_match_fn else None
        if cancelled.is_set() or time.perf_counter() >= deadline:
            return None
        output = None
        if matched is not None:
            output = self.reflex_fn(req.text) if self.reflex_fn else matched
        elif self.reflex_match_fn is None and self.reflex_fn is not None:
            output = self.reflex_fn(req.text)
        if output is not None:
            tier = IntelligenceTier.SYSTEM_1
        else:
            tier = self.classify_tier(req.text)
            backend = self.system3_fn if tier == IntelligenceTier.SYSTEM_3 else self.system2_fn
            if backend is None:
                return tier, ExecutiveOutcome("Execution backend unavailable.", "failed", "no_backend")
            context = self._build_context(req)
            context.update(cancel_event=cancelled, deadline=deadline)
            if cancelled.is_set() or time.perf_counter() >= deadline:
                return None
            output = backend(req.text, context)
        # NOTE: no post-backend cancellation check here. If the backend
        # produced an outcome, it must be returned so the deadline finisher
        # can settle the claim with the truth; timing policy lives in handle().

        if isinstance(output, ExecutiveOutcome):
            outcome = output
        elif isinstance(output, tuple):
            response, verified = output
            status = "completed" if verified else "verification_failed"
            outcome = ExecutiveOutcome(response, status, "backend_postcondition" if verified else "", verified)
        else:
            outcome = ExecutiveOutcome(str(output or ""))
        needs_verification = not outcome.verified and tier != IntelligenceTier.SYSTEM_2
        if self.verifier_fn and outcome.status == "completed" and (needs_verification or req.metadata):
            verified, evidence = self.verifier_fn(req, outcome.response)
            outcome = ExecutiveOutcome(outcome.response, "completed" if verified else "verification_failed", evidence, verified)
        return tier, outcome

    def _build_context(self, req: ExecutiveRequest) -> dict[str, Any]:
        context = {
            "world_state": self.world_state.snapshot(query=req.text, max_chars=1200),
            "memory_context": "",
        }
        if self.memory_service is not None:
            context["memory_context"] = self.memory_service.retrieve(req.text, limit=5).get("context", "")
        return context

    def _release_claim(self, idem_key: tuple[str, str, str]) -> None:
        """Delete a still-IN_FLIGHT claim so the request can execute on retry."""
        if getattr(self, "_closed", False):
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM exec_idempotency WHERE principal_id=? AND request_id=? AND payload_hash=? AND status='IN_FLIGHT'",
                    idem_key)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _update_claim(self, idem_key: tuple[str, str, str], result: ExecutiveResult,
                      *, only_inflight: bool = False) -> ExecutiveResult:
        if getattr(self, "_closed", False):
            return result
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                where = "WHERE principal_id=? AND request_id=? AND payload_hash=?"
                if only_inflight:
                    where += " AND status='IN_FLIGHT'"
                cur = self._conn.execute(
                    f"""
                    UPDATE exec_idempotency
                    SET tier=?, status=?, response=?, verified=?, verification_evidence=?, error=?, updated_at=?
                    {where}
                    """,
                    (
                        result.tier.value,
                        result.status,
                        result.response,
                        1 if result.verified else 0,
                        result.verification_evidence,
                        result.error,
                        now,
                        idem_key[0],
                        idem_key[1],
                        idem_key[2],
                    ),
                )
                changed = cur.rowcount
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            if only_inflight and not changed:
                # The finisher already settled this claim; return the truth.
                row = self._conn.execute(
                    "SELECT * FROM exec_idempotency WHERE principal_id=? AND request_id=? AND payload_hash=?",
                    idem_key).fetchone()
                if row is not None:
                    return ExecutiveResult(
                        request_id=row["request_id"],
                        tier=IntelligenceTier(row["tier"]),
                        status=row["status"],
                        response=row["response"],
                        verified=bool(row["verified"]),
                        verification_evidence=row["verification_evidence"],
                        error=row["error"],
                        elapsed_ms=0.0,
                    )
        bus.publish(
            "executive.request.completed",
            request_id=result.request_id,
            tier=result.tier.value,
            status=result.status,
            verified=result.verified,
        )
        return result

from __future__ import annotations

import hashlib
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
from core.execution_policy import (
    TRUST_AUTHENTICATED_REMOTE_OWNER,
    TRUST_LOCAL_OWNER,
    TRUST_UNKNOWN,
    trust_context,
)
from core.world_state import WorldStateService, get_world_state


class IntelligenceTier(str, Enum):
    SYSTEM_1 = "SYSTEM_1"  # Deterministic local reflex
    SYSTEM_2 = "SYSTEM_2"  # Fast contextual model
    SYSTEM_3 = "SYSTEM_3"  # Deep reasoning / multi-step mission


@dataclass
class ExecutiveRequest:
    request_id: str
    text: str
    source: str = "unauthenticated"
    principal_id: str = "anonymous"
    trust_level: str = TRUST_UNKNOWN  # Fail-closed: callers must explicitly authenticate
    required_permissions: tuple[str, ...] = ()
    granted_permissions: tuple[str, ...] = ()
    deadline_s: float = 60.0
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def payload_hash(self) -> str:
        raw = json.dumps(
            {
                "text": self.text,
                "source": self.source,
                "required_permissions": list(self.required_permissions),
            },
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass
class ExecutiveResult:
    request_id: str
    tier: IntelligenceTier
    status: str  # completed | denied | cancelled | failed | duplicate_ignored
    response: str
    verified: bool = False
    verification_evidence: str = ""
    error: Optional[str] = None
    elapsed_ms: float = 0.0


_COMPLEX_MISSION_RE = re.compile(
    r"\b(refactor|implement|debug|benchmark|deploy|migrate|investigate|architect|build|create a multi-step|analyze the codebase)\b",
    re.IGNORECASE,
)

_ALLOWED_TRUST_LEVELS = {TRUST_LOCAL_OWNER, TRUST_AUTHENTICATED_REMOTE_OWNER}


class ExecutiveBrain:
    """Authoritative execution coordinator with fail-closed auth, persistent idempotency,
    per-tool permission checks, trust-context isolation, cancellation, and postcondition verification.
    """

    def __init__(
        self,
        *,
        db_path: Path | str = ":memory:",
        world_state: Optional[WorldStateService] = None,
        reflex_match_fn: Optional[Callable[[str], Optional[str]]] = None,
        reflex_fn: Optional[Callable[[str], Optional[str]]] = None,
        system2_fn: Optional[Callable[[str, dict[str, Any]], str]] = None,
        system3_fn: Optional[Callable[[str, dict[str, Any]], tuple[str, bool]]] = None,
        verifier_fn: Optional[Callable[[ExecutiveRequest, str], tuple[bool, str]]] = None,
        memory_service: Any = None,
        max_concurrent: int = 4,
    ) -> None:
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
        self._inflight_keys: set[tuple[str, str, str]] = set()
        self._cancelled_ids: set[str] = set()

        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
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
                    PRIMARY KEY (principal_id, request_id, payload_hash)
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def cancel(self, request_id: str) -> None:
        with self._lock:
            self._cancelled_ids.add(request_id)

    def _is_cancelled(self, request_id: str) -> bool:
        with self._lock:
            return request_id in self._cancelled_ids

    def _authorize(self, req: ExecutiveRequest) -> tuple[bool, str]:
        """Enforce trust level and per-tool permissions outside the language model."""
        # Never allow metadata to escalate trust
        if req.trust_level not in _ALLOWED_TRUST_LEVELS:
            return False, f"untrusted_principal:{req.trust_level}"
        if not req.principal_id or req.principal_id == "anonymous":
            return False, "missing_authenticated_principal"
        missing = [p for p in req.required_permissions if p not in set(req.granted_permissions)]
        if missing:
            return False, f"missing_permissions:{','.join(missing)}"
        return True, "authorized"

    def classify_tier(self, text: str, *, has_reflex_match: bool = False) -> IntelligenceTier:
        if has_reflex_match:
            return IntelligenceTier.SYSTEM_1
        if _COMPLEX_MISSION_RE.search(text or "") or len((text or "").split()) > 35:
            return IntelligenceTier.SYSTEM_3
        return IntelligenceTier.SYSTEM_2

    def handle(self, req: ExecutiveRequest) -> ExecutiveResult:
        t0 = time.perf_counter()

        # 1. Authorize BEFORE any cache lookup, reflex execution, or context assembly
        ok, auth_reason = self._authorize(req)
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

        if self._is_cancelled(req.request_id):
            return ExecutiveResult(
                request_id=req.request_id,
                tier=IntelligenceTier.SYSTEM_1,
                status="cancelled",
                response="",
                verified=False,
                error="cancelled",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        idem_key = (req.principal_id, req.request_id, req.payload_hash())

        # 2. Persistent idempotency & inflight deduplication scoped to (principal, request_id, payload_hash)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM exec_idempotency WHERE principal_id=? AND request_id=? AND payload_hash=?",
                idem_key,
            ).fetchone()
            if row is not None:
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
            if idem_key in self._inflight_keys:
                return ExecutiveResult(
                    request_id=req.request_id,
                    tier=IntelligenceTier.SYSTEM_1,
                    status="duplicate_ignored",
                    response="",
                    verified=False,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )
            self._inflight_keys.add(idem_key)

        acquired = self._sem.acquire(timeout=min(2.0, max(0.05, req.deadline_s)))
        if not acquired:
            with self._lock:
                self._inflight_keys.discard(idem_key)
            return ExecutiveResult(
                request_id=req.request_id,
                tier=IntelligenceTier.SYSTEM_1,
                status="failed",
                response="Execution concurrency budget exhausted.",
                verified=False,
                error="concurrency_timeout",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        token = trust_context.set(req.trust_level)
        try:
            if (time.perf_counter() - t0) > req.deadline_s:
                return self._persist_result(
                    idem_key,
                    ExecutiveResult(
                        request_id=req.request_id,
                        tier=IntelligenceTier.SYSTEM_1,
                        status="failed",
                        response="Request deadline exceeded before execution.",
                        verified=False,
                        error="deadline_exceeded",
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    ),
                )

            # 3. Deterministic reflex check BEFORE memory/world-state assembly
            if self.reflex_match_fn is not None:
                matched = self.reflex_match_fn(req.text)
                if matched is not None:
                    out_text = self.reflex_fn(req.text) if self.reflex_fn else matched
                    return self._verify_and_finish(req, idem_key, IntelligenceTier.SYSTEM_1, out_text or "", t0)
            elif self.reflex_fn is not None:
                reflex_out = self.reflex_fn(req.text)
                if reflex_out is not None:
                    return self._verify_and_finish(req, idem_key, IntelligenceTier.SYSTEM_1, reflex_out, t0)

            tier = self.classify_tier(req.text, has_reflex_match=False)

            # 4. Never silently downgrade SYSTEM_3 missions into SYSTEM_2 chat
            if tier == IntelligenceTier.SYSTEM_3:
                if self.system3_fn is None:
                    return self._persist_result(
                        idem_key,
                        ExecutiveResult(
                            request_id=req.request_id,
                            tier=IntelligenceTier.SYSTEM_3,
                            status="failed",
                            response="Complex mission backend unavailable.",
                            verified=False,
                            error="system3_backend_unavailable",
                            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        ),
                    )
                ctx = self._build_context(req)
                out_text, fn_verified = self.system3_fn(req.text, ctx)
                if self._is_cancelled(req.request_id):
                    return self._persist_result(
                        idem_key,
                        ExecutiveResult(
                            request_id=req.request_id,
                            tier=IntelligenceTier.SYSTEM_3,
                            status="cancelled",
                            response="",
                            verified=False,
                            error="cancelled",
                            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        ),
                    )
                return self._verify_and_finish(
                    req,
                    idem_key,
                    IntelligenceTier.SYSTEM_3,
                    out_text,
                    t0,
                    callback_verified=fn_verified,
                )

            if self.system2_fn is not None:
                ctx = self._build_context(req)
                out_text = self.system2_fn(req.text, ctx)
                return self._verify_and_finish(req, idem_key, IntelligenceTier.SYSTEM_2, out_text, t0)

            return self._persist_result(
                idem_key,
                ExecutiveResult(
                    request_id=req.request_id,
                    tier=tier,
                    status="failed",
                    response="No execution backend configured for this tier.",
                    verified=False,
                    error="no_backend",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                ),
            )
        except Exception as exc:
            return self._persist_result(
                idem_key,
                ExecutiveResult(
                    request_id=req.request_id,
                    tier=IntelligenceTier.SYSTEM_2,
                    status="failed",
                    response="Execution failed with an internal error.",
                    verified=False,
                    error=str(exc),
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                ),
            )
        finally:
            trust_context.reset(token)
            self._sem.release()
            with self._lock:
                self._inflight_keys.discard(idem_key)

    def _build_context(self, req: ExecutiveRequest) -> dict[str, Any]:
        ctx: dict[str, Any] = {
            "world_state": self.world_state.snapshot(max_chars=1200),
            "memory_context": "",
        }
        if self.memory_service is not None:
            mem_res = self.memory_service.retrieve(req.text, limit=5)
            ctx["memory_context"] = mem_res.get("context", "")
        return ctx

    def _verify_and_finish(
        self,
        req: ExecutiveRequest,
        idem_key: tuple[str, str, str],
        tier: IntelligenceTier,
        out_text: str,
        t0: float,
        *,
        callback_verified: bool = False,
    ) -> ExecutiveResult:
        verified = False
        evidence = "unverified_output"
        if self.verifier_fn is not None:
            verified, evidence = self.verifier_fn(req, out_text)
        elif tier == IntelligenceTier.SYSTEM_3 and callback_verified:
            verified = True
            evidence = "system3_postcondition_ok"

        status = "completed" if (tier != IntelligenceTier.SYSTEM_3 or verified) else "failed"
        res = ExecutiveResult(
            request_id=req.request_id,
            tier=tier,
            status=status,
            response=out_text,
            verified=verified,
            verification_evidence=evidence,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
        if status == "completed" and tier != IntelligenceTier.SYSTEM_1:
            self._learn_after(req)
        return self._persist_result(idem_key, res)

    def _learn_after(self, req: ExecutiveRequest) -> None:
        if self.memory_service is not None:
            try:
                self.memory_service.learn_from_interaction(req.text)
            except Exception:
                pass

    def _persist_result(self, idem_key: tuple[str, str, str], result: ExecutiveResult) -> ExecutiveResult:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO exec_idempotency (
                    principal_id, request_id, payload_hash, tier, status,
                    response, verified, verification_evidence, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idem_key[0],
                    idem_key[1],
                    idem_key[2],
                    result.tier.value,
                    result.status,
                    result.response,
                    1 if result.verified else 0,
                    result.verification_evidence,
                    result.error,
                    now,
                ),
            )
            self._conn.commit()
        bus.publish(
            "executive.request.completed",
            request_id=result.request_id,
            tier=result.tier.value,
            status=result.status,
            verified=result.verified,
        )
        return result

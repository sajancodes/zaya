from __future__ import annotations

import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from core.event_bus import bus
from core.execution_policy import (
    TRUST_AUTHENTICATED_REMOTE_OWNER,
    TRUST_LOCAL_OWNER,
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
    source: str = "owner_voice"
    trust_level: str = TRUST_LOCAL_OWNER
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)


@dataclass
class ExecutiveResult:
    request_id: str
    tier: IntelligenceTier
    status: str  # completed | denied | clarified | failed | duplicate_ignored
    response: str
    verified: bool = False
    error: Optional[str] = None
    elapsed_ms: float = 0.0


_COMPLEX_MISSION_RE = re.compile(
    r"\b(refactor|implement|debug|benchmark|deploy|migrate|investigate|architect|build|create a multi-step|analyze the codebase)\b",
    re.IGNORECASE,
)


class ExecutiveBrain:
    """Single authoritative execution coordinator implementing the 9-stage pipeline:
    INPUT -> INTENT -> CONTEXT -> GOAL -> RISK/PERMISSIONS -> ROUTING -> EXECUTION -> VERIFICATION -> MEMORY/REPORTING.
    """

    def __init__(
        self,
        *,
        world_state: Optional[WorldStateService] = None,
        reflex_fn: Optional[Callable[[str], Optional[str]]] = None,
        system2_fn: Optional[Callable[[str, dict[str, Any]], str]] = None,
        system3_fn: Optional[Callable[[str, dict[str, Any]], tuple[str, bool]]] = None,
        memory_service: Any = None,
    ) -> None:
        self.world_state = world_state or get_world_state()
        self.reflex_fn = reflex_fn
        self.system2_fn = system2_fn
        self.system3_fn = system3_fn
        self.memory_service = memory_service
        self._lock = threading.RLock()
        self._inflight_ids: set[str] = set()
        self._completed_ids: dict[str, ExecutiveResult] = {}

    def classify_tier(self, text: str, *, has_reflex_match: bool = False) -> IntelligenceTier:
        if has_reflex_match:
            return IntelligenceTier.SYSTEM_1
        if _COMPLEX_MISSION_RE.search(text or "") or len((text or "").split()) > 35:
            return IntelligenceTier.SYSTEM_3
        return IntelligenceTier.SYSTEM_2

    def handle(self, req: ExecutiveRequest) -> ExecutiveResult:
        t0 = time.perf_counter()

        # 1. Deduplicate & assign single accountable execution owner
        with self._lock:
            if req.request_id in self._completed_ids:
                return self._completed_ids[req.request_id]
            if req.request_id in self._inflight_ids:
                return ExecutiveResult(
                    request_id=req.request_id,
                    tier=IntelligenceTier.SYSTEM_1,
                    status="duplicate_ignored",
                    response="",
                    verified=False,
                )
            self._inflight_ids.add(req.request_id)

        try:
            # 2. Enforce trust boundary outside the LLM
            if req.trust_level not in {TRUST_LOCAL_OWNER, TRUST_AUTHENTICATED_REMOTE_OWNER}:
                return self._finish(
                    ExecutiveResult(
                        request_id=req.request_id,
                        tier=IntelligenceTier.SYSTEM_1,
                        status="denied",
                        response="External or untrusted sources cannot invoke executive actions.",
                        verified=True,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                )

            # 3. Context assembly (fresh world state + selective memory)
            ctx: dict[str, Any] = {
                "world_state": self.world_state.snapshot(max_chars=1200),
                "memory_context": "",
            }
            if self.memory_service is not None:
                mem_res = self.memory_service.retrieve(req.text, limit=5)
                ctx["memory_context"] = mem_res.get("context", "")

            # 4. Routing & Execution (Three-speed intelligence)
            # SYSTEM 1: Deterministic local reflex
            if self.reflex_fn is not None:
                reflex_out = self.reflex_fn(req.text)
                if reflex_out is not None:
                    res = ExecutiveResult(
                        request_id=req.request_id,
                        tier=IntelligenceTier.SYSTEM_1,
                        status="completed",
                        response=reflex_out,
                        verified=True,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                    self._learn_after(req)
                    return self._finish(res)

            tier = self.classify_tier(req.text, has_reflex_match=False)
            if tier == IntelligenceTier.SYSTEM_3 and self.system3_fn is not None:
                out_text, verified = self.system3_fn(req.text, ctx)
                res = ExecutiveResult(
                    request_id=req.request_id,
                    tier=IntelligenceTier.SYSTEM_3,
                    status="completed" if verified else "failed",
                    response=out_text,
                    verified=verified,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )
                if verified:
                    self._learn_after(req)
                return self._finish(res)

            if self.system2_fn is not None:
                out_text = self.system2_fn(req.text, ctx)
                res = ExecutiveResult(
                    request_id=req.request_id,
                    tier=IntelligenceTier.SYSTEM_2,
                    status="completed",
                    response=out_text,
                    verified=True,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )
                self._learn_after(req)
                return self._finish(res)

            return self._finish(
                ExecutiveResult(
                    request_id=req.request_id,
                    tier=tier,
                    status="failed",
                    response="No execution backend configured for this tier.",
                    verified=False,
                    error="no_backend",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )
            )
        finally:
            with self._lock:
                self._inflight_ids.discard(req.request_id)

    def _learn_after(self, req: ExecutiveRequest) -> None:
        if self.memory_service is not None:
            try:
                self.memory_service.learn_from_interaction(req.text)
            except Exception:
                pass

    def _finish(self, result: ExecutiveResult) -> ExecutiveResult:
        with self._lock:
            self._completed_ids[result.request_id] = result
            if len(self._completed_ids) > 500:
                oldest = next(iter(self._completed_ids))
                del self._completed_ids[oldest]
        bus.publish(
            "executive.request.completed",
            request_id=result.request_id,
            tier=result.tier.value,
            status=result.status,
            verified=result.verified,
        )
        return result

from __future__ import annotations

import logging
import secrets
import threading
from typing import Any, Optional

from core.conversational_gate import ConversationalGate, get_conversational_gate
from core.execution_policy import TRUST_LOCAL_OWNER
from core.executive_brain import AuthenticatedPrincipal, ExecutiveBrain
from core.proactive_and_verify import ProactiveScorer
from core.skills_registry import SkillEvolutionStore
from core.world_state import WorldStateService, get_world_state
from memory.unified_memory import UnifiedMemoryService, get_unified_memory
from services.messaging import MessagingCoordinator, get_messaging_coordinator

logger = logging.getLogger("zaya.runtime_bridge")


class ZayaRuntimeBridge:
    """Connects ExecutiveBrain, UnifiedMemoryService, WorldStateService,
    ConversationalGate, MessagingCoordinator, ProactiveScorer, and SkillEvolutionStore
    into the live desktop/agent runtime.
    """

    def __init__(
        self,
        *,
        memory: Optional[UnifiedMemoryService] = None,
        world_state: Optional[WorldStateService] = None,
        gate: Optional[ConversationalGate] = None,
        messaging: Optional[MessagingCoordinator] = None,
        proactive: Optional[ProactiveScorer] = None,
        skills: Optional[SkillEvolutionStore] = None,
        executive: Optional[ExecutiveBrain] = None,
    ) -> None:
        self.memory = memory or get_unified_memory()
        self.world_state = world_state or get_world_state()
        self.gate = gate or get_conversational_gate()
        self.messaging = messaging or get_messaging_coordinator()
        self.proactive = proactive or ProactiveScorer()
        self.skills = skills or SkillEvolutionStore()
        self._owner_token = secrets.token_urlsafe(24)
        self.executive = executive or ExecutiveBrain(
            world_state=self.world_state,
            memory_service=self.memory,
        )
        self.executive.register_session(
            self._owner_token,
            AuthenticatedPrincipal(
                principal_id="local_owner",
                trust_level=TRUST_LOCAL_OWNER,
                granted_permissions=("audio.control", "memory.write", "messaging.manage", "tools.local"),
            ),
        )
        self._bootstrapped = False
        self._lock = threading.Lock()

    def bootstrap(self) -> dict[str, Any]:
        """Recover interrupted messaging/executive state and migrate legacy memories if needed."""
        with self._lock:
            if self._bootstrapped:
                return {"already_bootstrapped": True}
            msg_rec = self.messaging.recover_on_restart()
            exec_rec = self.executive.recover_inflight()
            migrated = 0
            try:
                from memory.memory_manager import load_memory

                legacy = load_memory()
                if isinstance(legacy, dict) and not self.memory.export_all():
                    migrated = self.memory.migrate_from_legacy_dict(legacy, trust_level=TRUST_LOCAL_OWNER)
            except Exception as exc:
                logger.debug("Legacy memory migration skipped: %s", exc)
            self._bootstrapped = True
            return {
                "messaging_recovered": msg_rec,
                "executive_recovered": exec_rec,
                "legacy_migrated": migrated,
            }

    @property
    def owner_token(self) -> str:
        return self._owner_token

    def close(self) -> None:
        for comp in (self.executive, self.proactive, self.skills):
            try:
                comp.close()
            except Exception:
                pass


_global_bridge: Optional[ZayaRuntimeBridge] = None


def get_runtime_bridge() -> ZayaRuntimeBridge:
    global _global_bridge
    if _global_bridge is None:
        _global_bridge = ZayaRuntimeBridge()
    return _global_bridge


def bootstrap_runtime() -> dict[str, Any]:
    return get_runtime_bridge().bootstrap()


def shutdown_runtime() -> None:
    global _global_bridge
    if _global_bridge is not None:
        _global_bridge.close()
        _global_bridge = None

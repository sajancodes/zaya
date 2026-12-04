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
        if executive is None:
            from core.execution_policy import with_trust
            from core.fast_reflex import fast_reflex
            from core.proactive_and_verify import PostconditionVerifier

            _verifier = PostconditionVerifier()

            def _reflex_match(text: str):
                intent, score = fast_reflex.match(text)
                return intent if score >= 0.85 else None

            def _reflex_exec(text: str):
                with with_trust(TRUST_LOCAL_OWNER):
                    res = fast_reflex.handle(text)
                return (res.ack or "Standby mode activated.") if (res and res.matched) else None

            def _system2_exec(goal: str, context: dict[str, Any]) -> str:
                ws_ctx = context.get("world_state", {}).get("summary", "")
                mem_ctx = context.get("memory", {}).get("context", "")
                try:
                    from core import gemini as _gemini
                    prompt = goal
                    if ws_ctx or mem_ctx:
                        prompt = f"Context:\n{ws_ctx}\n{mem_ctx}\n\nRequest: {goal}".strip()
                    reply = _gemini.generate_text(prompt)
                    if reply and str(reply).strip():
                        return str(reply).strip()
                except Exception:
                    pass
                if ws_ctx:
                    return f"Observed state: {ws_ctx}"
                return f"Processed contextually: {goal}"

            def _system3_exec(goal: str, context: dict[str, Any]):
                try:
                    from core.mission_supervisor import get_supervisor
                    sup = get_supervisor()
                    with with_trust(TRUST_LOCAL_OWNER):
                        mission = sup.start_mission(goal)
                    return f"Mission {mission.id} started (status: {mission.status}): {goal}", False
                except Exception as exc:
                    return f"Mission start failed: {exc}", False

            def _verify_exec(req, output: str):
                out_low = (output or "").lower()
                if not output or any(bad in out_low for bad in ("failed:", "error:", "unavailable", "denied")):
                    return False, "output_indicates_failure"
                ctx = getattr(req, "metadata", None) or {}
                if "postcondition_file" in ctx:
                    fc = ctx["postcondition_file"]
                    return _verifier.verify_file_change(
                        fc["path"],
                        prev_sha256=fc.get("prev_sha256"),
                        expected_sha256=fc.get("expected_sha256"),
                        min_bytes=int(fc.get("min_bytes", 1)),
                    )
                if "postcondition_command" in ctx:
                    cc = ctx["postcondition_command"]
                    return _verifier.verify_command(
                        int(cc.get("returncode", 1)),
                        stdout=cc.get("stdout", ""),
                        expected_substring=cc.get("expected_substring", ""),
                    )
                if "postcondition_message" in ctx:
                    mc = ctx["postcondition_message"]
                    return _verifier.verify_message_delivery(
                        mc.get("provider_message_id"),
                        mc.get("state", "UNKNOWN"),
                        require_delivered=bool(mc.get("require_delivered", False)),
                    )
                intent, score = fast_reflex.match(req.text)
                if score >= 0.85:
                    if intent == "STANDBY_MODE":
                        from core.standby import is_standby
                        ok = is_standby()
                        return ok, ("verified_standby_active" if ok else "standby_not_active")
                    return True, f"verified_reflex:{intent}"
                return False, "no_observable_postcondition"

            self.executive = ExecutiveBrain(
                world_state=self.world_state,
                memory_service=self.memory,
                reflex_match_fn=_reflex_match,
                reflex_fn=_reflex_exec,
                system2_fn=_system2_exec,
                system3_fn=_system3_exec,
                verifier_fn=_verify_exec,
            )
        else:
            self.executive = executive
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
        self._bus_unsubs: list[Any] = []

    def _wire_world_state_events(self) -> None:
        if self._bus_unsubs:
            return
        from core.event_bus import bus

        def _on_workspace_changed(event=None):
            data = event if isinstance(event, dict) else (getattr(event, "data", None) or {})
            self.world_state.update(
                "desktop.foreground",
                {
                    "process_name": data.get("process_name", ""),
                    "window_title": data.get("window_title", ""),
                    "project_name": data.get("project_name", ""),
                },
                source="workspace_tracker",
                confidence=1.0,
                ttl_seconds=15.0,
            )

        def _on_standby_entered(event=None):
            data = event if isinstance(event, dict) else (getattr(event, "data", None) or {})
            self.world_state.update("assistant.standby", {"active": True, "reason": data.get("reason", "")}, source="standby", confidence=1.0, ttl_seconds=3600.0)

        def _on_standby_exited(event=None):
            data = event if isinstance(event, dict) else (getattr(event, "data", None) or {})
            self.world_state.update("assistant.standby", {"active": False, "reason": data.get("reason", "")}, source="standby", confidence=1.0, ttl_seconds=60.0)

        def _on_gate_state(event=None):
            data = event if isinstance(event, dict) else (getattr(event, "data", None) or {})
            self.world_state.update("voice.attention", {"state": data.get("state", "IDLE")}, source="conversational_gate", confidence=1.0, ttl_seconds=15.0)

        self._bus_unsubs.extend([
            bus.subscribe("workspace.changed", _on_workspace_changed),
            bus.subscribe("zaya.standby.entered", _on_standby_entered),
            bus.subscribe("zaya.standby.exited", _on_standby_exited),
            bus.subscribe("voice.gate.state", _on_gate_state),
        ])

    def bootstrap(self) -> dict[str, Any]:
        """Recover interrupted messaging/executive state and migrate legacy memories if needed."""
        with self._lock:
            if self._bootstrapped:
                return {"already_bootstrapped": True}
            self._wire_world_state_events()
            try:
                from core.workspace_context import tracker
                tracker.start_polling()
                self.world_state.refresh_live_observations(include_metrics=False)
            except Exception as exc:
                logger.debug("Workspace tracker start skipped: %s", exc)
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
        for unsub in self._bus_unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._bus_unsubs.clear()
        try:
            from core.workspace_context import tracker
            tracker.stop_polling()
        except Exception:
            pass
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

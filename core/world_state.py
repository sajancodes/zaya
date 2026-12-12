from __future__ import annotations

import copy
import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional


@dataclass
class Observation:
    key: str
    value: Any
    source: str
    timestamp: float
    monotonic_ts: float
    confidence: float = 1.0
    ttl_seconds: float = 30.0
    sensitivity: str = "normal"  # normal | sensitive

    def is_fresh(self, now_monotonic: Optional[float] = None) -> bool:
        m_now = now_monotonic if now_monotonic is not None else time.monotonic()
        return (m_now - self.monotonic_ts) <= self.ttl_seconds


class WorldStateService:
    """Authoritative situational awareness layer with monotonic freshness,
    immutable snapshots, relevance ranking, sensitivity filtering, and bounded state.
    """

    def __init__(
        self,
        clock: Optional[Callable[[], float]] = None,
        monotonic_clock: Optional[Callable[[], float]] = None,
        *,
        max_observations: int = 256,
        trusted_sources: Optional[set[str]] = None,
    ) -> None:
        self._clock = clock or time.time
        if monotonic_clock is not None:
            self._monotonic = monotonic_clock
        elif clock is not None:
            self._monotonic = clock
        else:
            self._monotonic = time.monotonic
        self.max_observations = max(16, max_observations)
        self.trusted_sources = trusted_sources
        self._lock = threading.RLock()
        self._observations: dict[str, Observation] = {}

    def update(
        self,
        key: str,
        value: Any,
        *,
        source: str,
        confidence: float = 1.0,
        ttl_seconds: float = 30.0,
        sensitivity: str = "normal",
    ) -> Optional[Observation]:
        if self.trusted_sources is not None and source not in self.trusted_sources:
            return None
        now = self._clock()
        m_now = self._monotonic()
        obs = Observation(
            key=key,
            value=copy.deepcopy(value),
            source=source,
            timestamp=now,
            monotonic_ts=m_now,
            confidence=max(0.0, min(1.0, confidence)),
            ttl_seconds=max(0.5, ttl_seconds),
            sensitivity="sensitive" if sensitivity == "sensitive" else "normal",
        )
        with self._lock:
            self._observations[key] = obs
            if len(self._observations) > self.max_observations:
                self._evict_locked(m_now)
        return copy.deepcopy(obs)

    def _evict_locked(self, m_now: float) -> None:
        stale = [k for k, v in self._observations.items() if not v.is_fresh(m_now)]
        for k in stale:
            del self._observations[k]
        while len(self._observations) > self.max_observations:
            oldest_k = min(self._observations, key=lambda k: self._observations[k].monotonic_ts)
            del self._observations[oldest_k]

    def get(self, key: str, *, allow_stale: bool = False, include_sensitive: bool = False) -> Optional[Observation]:
        m_now = self._monotonic()
        with self._lock:
            obs = self._observations.get(key)
            if obs is None:
                return None
            if obs.sensitivity == "sensitive" and not include_sensitive:
                return None
            if not allow_stale and not obs.is_fresh(m_now):
                return None
            return copy.deepcopy(obs)

    def get_live_system_metrics(self) -> dict[str, Any]:
        """Query authoritative live CPU/RAM/disk state on demand; failed telemetry gets confidence=0.0."""
        try:
            import psutil

            metrics = {
                "cpu_percent": psutil.cpu_percent(interval=0.0),
                "ram_percent": psutil.virtual_memory().percent,
                "disk_percent": psutil.disk_usage("/").percent,
            }
            self.update("system.metrics", metrics, source="psutil_live", confidence=1.0, ttl_seconds=5.0)
            return metrics
        except Exception as exc:
            err_metrics = {"error": str(exc)}
            self.update("system.metrics", err_metrics, source="psutil_live", confidence=0.0, ttl_seconds=5.0)
            return err_metrics

    def refresh_live_observations(self, *, include_metrics: bool = True) -> dict[str, Any]:
        """Query authoritative live desktop, media, task, mission, and system sources."""
        result: dict[str, Any] = {}

        # 1. Foreground application, window title, and active project
        try:
            from core.workspace_context import tracker
            fg = tracker.update()
            fg_clean = {
                "process_name": fg.get("process_name", ""),
                "window_title": fg.get("window_title", ""),
                "project_name": fg.get("project_name", ""),
            }
            self.update("desktop.foreground", fg_clean, source="workspace_tracker", confidence=1.0 if fg_clean["process_name"] else 0.3, ttl_seconds=10.0)
            result["foreground"] = fg_clean
        except Exception as exc:
            result["foreground_error"] = str(exc)

        # 2. Active session activities / media playback
        try:
            from core.session_activity import activity
            acts = activity.snapshot()
            self.update("activity.session", acts, source="session_activity", confidence=0.95, ttl_seconds=15.0)
            media_items = [a for a in acts if a.get("kind") == "media"]
            self.update(
                "media",
                {"playing": bool(media_items), "items": media_items},
                source="session_activity",
                confidence=0.95,
                ttl_seconds=15.0,
            )
            result["activities"] = acts
            result["media_playing"] = bool(media_items)
        except Exception as exc:
            result["activity_error"] = str(exc)

        # 3. Active runtime tasks & missions (never report completed/historical goals as active)
        try:
            from core.task_runtime import get_runtime
            active_tasks = [
                {"id": t.id, "goal": t.goal, "state": t.state}
                for t in get_runtime().list()
                if t.state in ("queued", "executing", "waiting_confirmation", "waiting_clarification")
            ]
            self.update("tasks.active", active_tasks, source="task_runtime", confidence=1.0, ttl_seconds=10.0)
            result["active_tasks"] = active_tasks
        except Exception:
            result["active_tasks"] = []

        try:
            from core.mission_supervisor import get_supervisor
            sup = get_supervisor()
            active_missions = [
                {"id": m.id, "goal": m.goal, "status": m.status}
                for m in getattr(sup, "_missions", {}).values()
                if getattr(m, "status", "") in ("running", "planning", "paused")
            ]
            self.update("missions.active", active_missions, source="mission_supervisor", confidence=1.0, ttl_seconds=10.0)
            result["active_missions"] = active_missions
        except Exception:
            result["active_missions"] = []

        # 4. Live system metrics
        if include_metrics:
            result["system_metrics"] = self.get_live_system_metrics()

        return result

    def purge_stale(self) -> int:
        m_now = self._monotonic()
        with self._lock:
            stale_keys = [k for k, v in self._observations.items() if not v.is_fresh(m_now)]
            for k in stale_keys:
                del self._observations[k]
            return len(stale_keys)

    def snapshot(
        self,
        *,
        query: str = "",
        max_chars: int = 1200,
        include_sensitive: bool = False,
    ) -> dict[str, Any]:
        """Return a bounded, permission-filtered, relevance-ranked fresh snapshot."""
        now = self._clock()
        m_now = self._monotonic()
        q_tokens = set(re.findall(r"[a-z0-9]+", (query or "").lower()))

        with self._lock:
            candidates = [
                copy.deepcopy(v)
                for v in self._observations.values()
                if v.is_fresh(m_now) and (include_sensitive or v.sensitivity != "sensitive")
            ]

        def _rank_key(obs: Observation) -> tuple[int, float, float]:
            hay = f"{obs.key} {obs.value}".lower()
            rel = sum(1 for t in q_tokens if t in hay) if q_tokens else 0
            return (rel, obs.confidence, obs.monotonic_ts)

        candidates.sort(key=_rank_key, reverse=True)

        selected: dict[str, dict[str, Any]] = {}
        summary_lines: list[str] = []
        used = 0
        budget = max(32, max_chars)

        for obs in candidates:
            val_str = json.dumps(obs.value, default=str) if not isinstance(obs.value, str) else obs.value
            prefix = f"{obs.key}: "
            remaining = budget - used - (1 if summary_lines else 0)
            if remaining <= len(prefix) + 4:
                break
            if len(prefix) + len(val_str) > remaining:
                val_str = val_str[: max(0, remaining - len(prefix) - 3)] + "..."
            line = prefix + val_str
            summary_lines.append(line)
            selected[obs.key] = {
                # Always the bounded text; the full structured value stays
                # available under "raw" for callers that genuinely need it.
                "value": val_str,
                "raw": obs.value,
                "source": obs.source,
                "age_s": round(max(0.0, m_now - obs.monotonic_ts), 2),
                "confidence": obs.confidence,
            }
            used += len(line) + (1 if len(summary_lines) > 1 else 0)

        return {
            "timestamp": now,
            "observations": selected,
            "summary": "\n".join(summary_lines),
        }


_global_world_state: Optional[WorldStateService] = None


def get_world_state() -> WorldStateService:
    global _global_world_state
    if _global_world_state is None:
        _global_world_state = WorldStateService()
    return _global_world_state

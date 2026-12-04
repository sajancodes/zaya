from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class Observation:
    key: str
    value: Any
    source: str
    timestamp: float
    confidence: float = 1.0
    ttl_seconds: float = 30.0

    def is_fresh(self, now: Optional[float] = None) -> bool:
        ts = now if now is not None else time.time()
        return (ts - self.timestamp) <= self.ttl_seconds


class WorldStateService:
    """Authoritative situational awareness layer with freshness, TTL expiration, and compact snapshots."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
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
    ) -> Observation:
        now = self._clock()
        obs = Observation(
            key=key,
            value=value,
            source=source,
            timestamp=now,
            confidence=max(0.0, min(1.0, confidence)),
            ttl_seconds=max(0.5, ttl_seconds),
        )
        with self._lock:
            self._observations[key] = obs
        return obs

    def get(self, key: str, *, allow_stale: bool = False) -> Optional[Observation]:
        now = self._clock()
        with self._lock:
            obs = self._observations.get(key)
            if obs is None:
                return None
            if not allow_stale and not obs.is_fresh(now):
                return None
            return obs

    def get_live_system_metrics(self) -> dict[str, Any]:
        """Query authoritative live CPU/RAM/disk state on demand and refresh world state."""
        metrics: dict[str, Any] = {}
        try:
            import psutil

            metrics = {
                "cpu_percent": psutil.cpu_percent(interval=0.0),
                "ram_percent": psutil.virtual_memory().percent,
                "disk_percent": psutil.disk_usage("/").percent,
            }
        except Exception as exc:
            metrics = {"error": str(exc)}
        self.update("system.metrics", metrics, source="psutil_live", confidence=1.0, ttl_seconds=5.0)
        return metrics

    def purge_stale(self) -> int:
        now = self._clock()
        with self._lock:
            stale_keys = [k for k, v in self._observations.items() if not v.is_fresh(now)]
            for k in stale_keys:
                del self._observations[k]
            return len(stale_keys)

    def snapshot(self, *, max_chars: int = 1200) -> dict[str, Any]:
        """Return a compact, fresh snapshot of current situational state."""
        now = self._clock()
        with self._lock:
            fresh = {
                k: {
                    "value": v.value,
                    "source": v.source,
                    "age_s": round(max(0.0, now - v.timestamp), 2),
                    "confidence": v.confidence,
                }
                for k, v in self._observations.items()
                if v.is_fresh(now)
            }
        summary_lines = []
        used = 0
        for k in sorted(fresh):
            line = f"{k}: {fresh[k]['value']}"
            if used + len(line) > max_chars and summary_lines:
                break
            summary_lines.append(line)
            used += len(line) + 1
        return {
            "timestamp": now,
            "observations": fresh,
            "summary": "\n".join(summary_lines),
        }


_global_world_state: Optional[WorldStateService] = None


def get_world_state() -> WorldStateService:
    global _global_world_state
    if _global_world_state is None:
        _global_world_state = WorldStateService()
    return _global_world_state

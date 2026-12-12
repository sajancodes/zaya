"""Robust Standby Mode controller for Zaya.

When standby mode is activated:
- All ongoing tasks, coding jobs, missions, and shell executions are ceased.
- All background monitoring (system health, topics, screen watchers) is paused.
- All proactive speech and unsolicited announcements are ceased.
- The assistant remains completely silent and inactive.
- The assistant listens exclusively for the wake word 'Zaya' to reactivate.
- No other voice inputs or commands are acknowledged or processed until the wake word is detected.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Callable

logger = logging.getLogger(__name__)

_lock = threading.RLock()
_is_standby: bool = False
_standby_activated_at: float = 0.0
_standby_reason: str = ""

_enter_callbacks: list[Callable[[str], None]] = []
_exit_callbacks: list[Callable[[str], None]] = []

# Wake word pattern matching direct vocative addressing of 'Zaya' (NOT third-person mentions)
WAKE_WORD_PATTERN = re.compile(
    r"^(?:hey|ok|okay|hi|yo|hello|namaste|wake\s+up)?[,:]?\s*zaya(?:\s+wake\s+up)?(?:[,:!\s?]|$)|,\s*zaya[?!.,\s]*$",
    re.IGNORECASE,
)
# Declarative continuations after the name are mentions, not wake calls
# ("Zaya can do anything"); commands/questions after the name are address.
_WAKE_COMMAND_RE = re.compile(
    r"^(?:open|close|play|pause|stop|mute|unmute|set|check|status|what|who|when|where|why|how|"
    r"can\s+(?:you|u)|could\s+(?:you|u)|would\s+(?:you|u)|will\s+(?:you|u)|please|tell|remind|send|call|"
    r"search|run|go|switch|turn|show|find|create|write|type|save|remember|forget|delete|read|help|"
    r"list|lock|restart|shutdown|user|wake)\b",
    re.IGNORECASE,
)
_THIRD_PERSON_ZAYA_RE = re.compile(
    r"^zaya\s+(?:is|was|are|were|in|on|at|has|had|said|did|does|will|would|can't|couldn't)\b",
    re.IGNORECASE,
)


def is_standby() -> bool:
    """Return True if Zaya is currently in standby mode."""
    with _lock:
        return _is_standby


def get_standby_info() -> dict:
    """Return diagnostic metadata about current standby state."""
    with _lock:
        return {
            "active": _is_standby,
            "activated_at": _standby_activated_at,
            "reason": _standby_reason,
            "uptime_seconds": (time.time() - _standby_activated_at) if _is_standby else 0.0,
        }


def check_wake_word(text: str) -> bool:
    """Check if the provided text directly addresses 'Zaya' as a wake word."""
    clean = (text or "").strip()
    if not clean:
        return False
    if _THIRD_PERSON_ZAYA_RE.match(clean):
        return False
    m = WAKE_WORD_PATTERN.match(clean)
    if m:
        rest = clean[m.end():].strip(" ,.!?")
        if rest and not _WAKE_COMMAND_RE.match(rest):
            return False
        return True
    return bool(WAKE_WORD_PATTERN.search(clean))


def enter_standby(reason: str = "requested") -> bool:
    """Activate standby mode immediately.
    
    Ceases all ongoing tasks, monitoring, and proactive responses.
    Puts Zaya into a silent, inactive state waiting exclusively for the wake word 'Zaya'.
    """
    global _is_standby, _standby_activated_at, _standby_reason
    with _lock:
        if _is_standby:
            return False
        _is_standby = True
        _standby_activated_at = time.time()
        _standby_reason = reason

    logger.info("Zaya entering standby mode: %s", reason)

    # 1. Cease running coding jobs
    try:
        from core.coding_jobs import get_jobs
        get_jobs().stop()
    except Exception as e:
        logger.debug("Standby: error stopping coding jobs: %s", e)

    # 2. Cancel active missions
    try:
        from core.mission_supervisor import get_supervisor
        get_supervisor().cancel_active_missions()
    except Exception as e:
        logger.debug("Standby: error cancelling missions: %s", e)

    # 3. Cancel running tasks in runtime
    try:
        from core.task_runtime import get_runtime
        runtime = get_runtime()
        for t in runtime.list():
            if t.state in ("queued", "executing", "waiting_confirmation", "waiting_clarification"):
                runtime.transition(t.id, "cancelled", error="Zaya entered standby mode")
    except Exception as e:
        logger.debug("Standby: error cancelling runtime tasks: %s", e)

    # 4. Cancel active shell sessions
    try:
        from core.shell_session import sessions
        for sid in list(sessions.processes.keys()):
            sessions.cancel(sid)
    except Exception as e:
        logger.debug("Standby: error cancelling shell sessions: %s", e)

    # 5. Stop/pause passive screen watchers
    try:
        from core.passive_screen_watcher import passive_screen_watcher
        if hasattr(passive_screen_watcher, "stop"):
            passive_screen_watcher.stop()
    except Exception:
        pass

    # 6. Notify event bus
    try:
        from core.event_bus import bus
        bus.publish("zaya.standby.entered", reason=reason)
    except Exception:
        pass

    # 7. Execute registered enter callbacks
    with _lock:
        callbacks = list(_enter_callbacks)
    for cb in callbacks:
        try:
            cb(reason)
        except Exception as e:
            logger.error("Standby enter callback error: %s", e)

    return True


def exit_standby(reason: str = "wake word detected") -> bool:
    """Deactivate standby mode and resume normal operations."""
    global _is_standby, _standby_reason
    with _lock:
        if not _is_standby:
            return False
        _is_standby = False
        _standby_reason = ""

    logger.info("Zaya exiting standby mode: %s", reason)

    # 1. Resume passive screen watcher if present
    try:
        from core.passive_screen_watcher import passive_screen_watcher
        if hasattr(passive_screen_watcher, "start"):
            passive_screen_watcher.start()
    except Exception:
        pass

    # 2. Notify event bus
    try:
        from core.event_bus import bus
        bus.publish("zaya.standby.exited", reason=reason)
    except Exception:
        pass

    # 3. Execute registered exit callbacks
    with _lock:
        callbacks = list(_exit_callbacks)
    for cb in callbacks:
        try:
            cb(reason)
        except Exception as e:
            logger.error("Standby exit callback error: %s", e)

    return True


def register_standby_callbacks(
    on_enter: Callable[[str], None] | None = None,
    on_exit: Callable[[str], None] | None = None,
) -> None:
    """Register lifecycle callbacks for standby activation and deactivation."""
    with _lock:
        if on_enter and on_enter not in _enter_callbacks:
            _enter_callbacks.append(on_enter)
        if on_exit and on_exit not in _exit_callbacks:
            _exit_callbacks.append(on_exit)


def reset_standby_for_tests() -> None:
    """Reset standby state for testing purposes."""
    global _is_standby, _standby_activated_at, _standby_reason
    with _lock:
        _is_standby = False
        _standby_activated_at = 0.0
        _standby_reason = ""
        _enter_callbacks.clear()
        _exit_callbacks.clear()

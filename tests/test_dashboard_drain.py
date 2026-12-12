"""Dashboard command loop: shutdown drains queued commands with failure envelopes."""
import asyncio
from types import SimpleNamespace

import pytest


def test_dashboard_shutdown_drains_queued_commands(monkeypatch):
    import core.remote_commands as rc
    from core.remote_commands import RemoteCommandGate
    from main import ZayaLive

    gate = RemoteCommandGate(publish=None)
    monkeypatch.setattr(rc, "_gate", gate)
    gate.submit("turn on light", request_id="rid-1", source="dashboard")
    gate.submit("play music", request_id="rid-2", source="dashboard")

    queue = asyncio.Queue()
    queue.put_nowait({"text": "turn on light", "request_id": "rid-1"})
    queue.put_nowait({"text": "play music", "request_id": "rid-2"})
    queue.put_nowait("legacy-plain-string")
    queue.put_nowait({"text": "no request id"})

    bot = object.__new__(ZayaLive)
    bot._dashboard = SimpleNamespace(_command_queue=queue)

    async def _dying_loop(dashboard, get_gate):
        raise RuntimeError("shutting down")

    bot._dashboard_command_loop = _dying_loop
    with pytest.raises(RuntimeError):
        asyncio.run(bot._process_dashboard_commands())
    assert queue.empty()
    for rid in ("rid-1", "rid-2"):
        cmd = gate.get(rid)
        assert cmd.status == "failed"
        assert cmd.error == "Zaya is shutting down."


def test_fetch_notice_item_finds_due_reminder(monkeypatch):
    """_fetch_notice_item must resolve get_reminders (regression: NameError loop)."""
    import core.reminders as reminders_mod
    from main import ZayaLive

    class _Stub:
        def next_due(self):
            return {"id": "r1", "text": "stretch"}

    monkeypatch.setattr(reminders_mod, "get_reminders", lambda: _Stub())
    bot = object.__new__(ZayaLive)
    item, reminder_notice, relay_notice, coding, sentinel_notice = bot._fetch_notice_item(
        manager=None, ig_store=None, busy=False, busy_sleep=False)
    assert item == {"id": "r1", "text": "stretch"}
    assert reminder_notice is True and not relay_notice and not coding and not sentinel_notice


def test_dashboard_none_dashboard_skips_drain():
    from main import ZayaLive
    bot = object.__new__(ZayaLive)
    bot._dashboard = None
    asyncio.run(bot._process_dashboard_commands())  # early return, no raise

from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import MagicMock

import pytest

from core.audio_pipeline import AudioPlaybackPipeline


def test_audio_pipeline_recovers_from_stream_write_error_and_odd_bytes(monkeypatch):
    async def _run():
        q: asyncio.Queue[bytes] = asyncio.Queue()
        ui = MagicMock()
        echo = MagicMock()
        speaking_states: list[bool] = []

        writes: list[bytes] = []
        open_calls: list[object] = []

        class FakeStream:
            def __init__(self, fail_first: bool = False):
                self.fail_first = fail_first
                self.latency = 0.05

            def start(self):
                pass

            def write(self, data: bytes):
                if self.fail_first:
                    self.fail_first = False
                    raise RuntimeError("PortAudio device disconnected")
                writes.append(data)

            def stop(self):
                pass

            def close(self):
                pass

        def fake_raw_output_stream(**kwargs):
            open_calls.append(kwargs.get("device"))
            return FakeStream(fail_first=(len(open_calls) == 1))

        fake_sd = types.SimpleNamespace(RawOutputStream=fake_raw_output_stream)
        monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
        monkeypatch.setattr("memory.config_manager.get_output_device", lambda: "")
        monkeypatch.setattr("core.audio_devices.resolve", lambda name, kind: None)

        pipeline = AudioPlaybackPipeline(
            audio_in_queue=q,
            ui=ui,
            echo_guard=echo,
            viseme_tracker=None,
            set_speaking_cb=lambda val: speaking_states.append(val),
        )

        # Put an odd-length chunk (5 bytes -> aligned to 4 bytes)
        await q.put(b"\x01\x00\x02\x00\xff")

        task = asyncio.create_task(pipeline.run())
        for _ in range(40):
            if writes:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(open_calls) >= 2
        assert writes == [b"\x01\x00\x02\x00"]
        assert speaking_states[0] is True
        assert speaking_states[-1] is False

    asyncio.run(_run())

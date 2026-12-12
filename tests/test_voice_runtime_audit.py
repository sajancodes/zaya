import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from main import ZayaLive


def test_live_drops_audio_and_rejects_tool_without_an_authorized_turn():
    async def check():
        async def responses():
            yield SimpleNamespace(
                data=b"unsolicited", server_content=None, tool_call_cancellation=None,
                tool_call=SimpleNamespace(function_calls=[SimpleNamespace(id="old", name="file_controller")]),
            )
            raise asyncio.CancelledError

        host = object.__new__(ZayaLive)
        session = SimpleNamespace(receive=responses, send_tool_response=AsyncMock())
        host.session = session
        host._voice_mark = Mock()
        host._wake_enabled = False
        host.audio_in_queue = asyncio.Queue()
        workers = Mock()
        try:
            await host._receive_messages(workers)
        except asyncio.CancelledError:
            pass
        assert host.audio_in_queue.empty()
        workers.create_task.assert_not_called()
        assert session.send_tool_response.await_args.kwargs["function_responses"][0].id == "old"

    asyncio.run(check())


def test_modular_voice_archives_even_if_capture_fails():
    async def check():
        host = object.__new__(ZayaLive)
        host._voice_input_trust = lambda: "local_owner"
        host._begin_owner_goal = Mock()
        host._conversation_write = AsyncMock()
        host._runtime_bridge = SimpleNamespace(capture_owner_turn=Mock(side_effect=OSError("fixture")))
        host.ui = SimpleNamespace(write_log=Mock())
        host._session_log = []
        host._dashboard = None
        host._local_on_user_text("I bought a new laptop today.", "en", "microphone")
        await asyncio.sleep(0)
        host._conversation_write.assert_awaited_once_with("append", "user", "I bought a new laptop today.")
        assert host._session_log == ["User: I bought a new laptop today."]

    asyncio.run(check())


def test_tool_needs_owner_intent_to_capture_memory_or_open_archive(monkeypatch):
    from memory import config_manager

    monkeypatch.setattr(config_manager, "get_automatic_memory_enabled", lambda: False)

    async def check():
        host = object.__new__(ZayaLive)
        host.ui = SimpleNamespace(set_state=Mock())
        for name, args in (
            ("save_memory", {"key": "office", "value": "Pokhara"}),
            ("semantic_recall", {"action": "store", "text": "I work in Pokhara."}),
            ("semantic_recall", {"action": "delete", "id": "saved-note"}),
            ("conversation_history", {}),
        ):
            call = SimpleNamespace(id=name, name=name, args=args)
            result = await host._execute_tool_impl(call, owner_goal="Summarize this webpage.")
            assert result.response["result"]["status"] == "failed"

    asyncio.run(check())


def test_desktop_microphone_forwards_audio_when_ptt_off_and_gates_when_ptt_on():
    host = object.__new__(ZayaLive)
    host.ui = SimpleNamespace(muted=False)
    host._wake_enabled = False
    host._phone_active = False
    host._phone_call_active = lambda: False
    host._ptt_enabled = False
    host._ptt_held = False
    host._companion_audio_active = False
    host._companion_tail_until = 0.0
    host._block_barge_input = Mock()
    host._voice_mark = Mock()
    host.out_queue = object()
    audio = SimpleNamespace(tobytes=lambda: b"voice")
    loop = Mock()

    host._microphone_input(audio, loop)
    loop.call_soon_threadsafe.assert_called_once_with(host._process_microphone_block, b"voice", host.out_queue)
    loop.reset_mock()
    host._ptt_enabled = True
    host._microphone_input(audio, loop)
    loop.call_soon_threadsafe.assert_not_called()
    host._ptt_held = True
    host._microphone_input(audio, loop)
    loop.call_soon_threadsafe.assert_called_once_with(host._process_microphone_block, b"voice", host.out_queue)


def test_voice_input_trust_allows_open_desktop_mic_when_ptt_off():
    from core.execution_policy import TRUST_LOCAL_OWNER, TRUST_UNKNOWN

    host = object.__new__(ZayaLive)
    host.ui = SimpleNamespace(muted=False)
    host._wake_enabled = False
    host._awake = True
    host._phone_active = False
    host._ptt_enabled = False
    host._ptt_voice_at = 0.0

    assert host._voice_input_trust() == TRUST_LOCAL_OWNER
    host._ptt_enabled = True
    assert host._voice_input_trust() == TRUST_UNKNOWN
    host.ui.muted = True
    host._ptt_enabled = False
    assert host._voice_input_trust() == TRUST_UNKNOWN


def test_ui_interrupt_runs_on_the_audio_loop():
    async def check():
        host = object.__new__(ZayaLive)
        host._loop = asyncio.get_running_loop()
        host.audio_in_queue = asyncio.Queue()
        host.audio_in_queue.put_nowait(b"old audio")
        host._turn_done_event = asyncio.Event()
        host._turn_done_event.set()
        host._visemes = Mock()
        host.ui = Mock()
        calls = []
        host.set_speaking = lambda state: calls.append((asyncio.get_running_loop(), state))
        await asyncio.to_thread(host.interrupt, "keyboard")
        await asyncio.sleep(0)
        assert calls == [(host._loop, False)]
        assert host.audio_in_queue.empty()
        assert not host._turn_done_event.is_set()

    asyncio.run(check())


def test_provider_change_interrupts_offline_retry_and_clears_old_handle():
    async def check():
        host = object.__new__(ZayaLive)
        host._loop = asyncio.get_running_loop()
        host._reconnect_event = asyncio.Event()
        host._resume_handle = "old"
        host._conversation_write = AsyncMock()
        host.request_reconnect(keep_context=False, reason="engine settings")
        await asyncio.wait_for(host._wait_for_retry(60), timeout=1)
        assert host._resume_handle is None
        assert not host._reconnect_event.is_set()
        host._conversation_write.assert_awaited_once_with("clear_handle")

    asyncio.run(check())

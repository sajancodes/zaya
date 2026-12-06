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

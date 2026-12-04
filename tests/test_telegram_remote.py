from unittest.mock import Mock

import pytest

from core.execution_policy import TRUST_AUTHENTICATED_REMOTE_OWNER
from plugins import telegram_remote as remote


def test_paired_text_is_attributed_to_the_remote_owner(monkeypatch):
    monkeypatch.setattr(remote, '_rate_ok', lambda chat_id: True)
    monkeypatch.setattr(remote, '_cfg', lambda: {'allowed_chat_ids': '123'})
    monkeypatch.setattr(remote, '_now', lambda: 1000)
    monkeypatch.setattr(remote, '_open_turn', Mock())
    monkeypatch.setattr(remote, '_attach_file', lambda chat_id, text: text)
    monkeypatch.setattr(remote, '_log', Mock())
    monkeypatch.setattr(remote, '_state', {})
    player = Mock()
    player.wake_get_state.return_value = {'enabled': False}
    message = {'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 123}, 'date': 995, 'text': 'What is open?'}

    remote._handle(player, message, 'fixture-token')

    player.on_text_command.assert_called_once_with('What is open?', trust=TRUST_AUTHENTICATED_REMOTE_OWNER)


@pytest.mark.parametrize('changes', [
    {'from': {}},
    {'from': {'id': 321}},
    {'date': None},
    {'date': 100},
    {'chat': {'id': 123, 'type': 'group'}},
])
def test_telegram_ignores_unverified_or_stale_messages(monkeypatch, changes):
    monkeypatch.setattr(remote, '_now', lambda: 1000)
    monkeypatch.setattr(remote, '_rate_ok', Mock(return_value=True))
    monkeypatch.setattr(remote, '_state', {})
    monkeypatch.setattr(remote, '_log', Mock())
    player = Mock()
    message = {'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 123}, 'date': 995, 'text': 'What is open?'}
    message.update(changes)

    remote._handle(player, message, 'fixture-token')

    remote._rate_ok.assert_not_called()
    player.on_text_command.assert_not_called()

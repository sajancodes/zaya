import os
from pathlib import Path
import pytest

from core.execution_policy import with_trust, TRUST_LOCAL_OWNER, classify, _classify_command
from core.shell_session import resolve_shell_path, default_working_dir, sessions
from core.git_utils import resolve_repo
from actions.terminal_exec import terminal_exec
from memory.config_manager import save_auto_execute_enabled, get_auto_execute_enabled


def test_default_working_dir_not_system32():
    cwd = default_working_dir()
    assert cwd.is_dir()
    if os.name == 'nt':
        win_dir = os.environ.get('SystemRoot', 'C:\\Windows').lower()
        assert not str(cwd).lower().startswith(win_dir)


def test_resolve_shell_path_shortcuts():
    desktop = resolve_shell_path('desktop')
    assert desktop == (Path.home() / 'Desktop').resolve()

    desktop_sub = resolve_shell_path('Desktop/chhut')
    assert desktop_sub == (Path.home() / 'Desktop' / 'chhut').resolve()

    tilde_sub = resolve_shell_path('~/Desktop/chhut')
    assert tilde_sub == (Path.home() / 'Desktop' / 'chhut').resolve()


def test_resolve_shell_path_mismatched_username():
    # If a path references C:\Users\sajan\Desktop\chhut, it should resolve to real user's Desktop/chhut
    target = resolve_shell_path('C:/Users/sajan/Desktop/chhut')
    if (Path.home() / 'Desktop' / 'chhut').is_dir():
        assert target == (Path.home() / 'Desktop' / 'chhut').resolve()


def test_classify_code_and_explorer():
    with with_trust(TRUST_LOCAL_OWNER):
        d_code = _classify_command('code "C:/Users/test/project"')
        assert d_code.level == 'normal'

        d_explorer = _classify_command('explorer "C:/Users/test/project"')
        assert d_explorer.level == 'read'


def test_auto_execute_bypasses_confirm(monkeypatch, tmp_path):
    monkeypatch.setattr("memory.config_manager.CONFIG_FILE", tmp_path / "api_keys.json")
    with with_trust(TRUST_LOCAL_OWNER):
        save_auto_execute_enabled(True)
        assert get_auto_execute_enabled() is True
        # Compound command would normally require confirm
        d = classify('dir && whoami')
        assert d.level == 'normal'


def test_terminal_exec_cd_handling():
    with with_trust(TRUST_LOCAL_OWNER):
        # Create a test session
        session_id = 'test_cd_session'
        res = terminal_exec({'action': 'run', 'command': 'cd Desktop', 'session_id': session_id})
        assert res.status == 'success'
        assert sessions.sessions[session_id] == (Path.home() / 'Desktop').resolve()

        # Test cd with chained command
        res2 = terminal_exec({'action': 'run', 'command': 'cd Desktop && whoami', 'session_id': session_id})
        assert res2.status in {'success', 'partial'}
        assert sessions.sessions[session_id] == (Path.home() / 'Desktop').resolve()


def test_terminal_exec_graceful_failure_on_invalid_cwd():
    with with_trust(TRUST_LOCAL_OWNER):
        res = terminal_exec({
            'action': 'run',
            'command': 'whoami',
            'cwd': 'Z:/NonExistentPath/123456789'
        })
        assert res.status == 'failed'
        assert 'Working directory' in res.summary

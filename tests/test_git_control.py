"""Unit tests for Git and GitHub control actions and capabilities.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock
import pytest

from actions.git_control import git_control, TOOL as GIT_TOOL
from actions.github_control import github_control, TOOL as GITHUB_TOOL
from core.execution_policy import TRUST_EXTERNAL_MESSAGE, TRUST_LOCAL_OWNER, with_trust
from core.git_utils import GitRepo, resolve_repo
from core.tools.routing import ToolRouter


@pytest.fixture
def temp_repo():
    """Create a temporary initialized Git repository."""
    temp_dir = tempfile.mkdtemp(prefix="zaya_test_git_")
    repo_path = Path(temp_dir)
    with with_trust(TRUST_LOCAL_OWNER):
        repo = GitRepo(repo_path, must_exist=False, create_if_missing=True)
        res = repo.operate("init", {"branch": "main"})
        assert res.status == "success", res.data.get("stderr") or res.summary

        # Configure dummy user for commits in test repo
        repo.run("config", "user.name", "sajancodes")
        repo.run("config", "user.email", "ab4290025@gmail.com")

    yield repo_path
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_trust_gate_blocks_external_callers(temp_repo):
    """External messages or untrusted callers must be refused."""
    with with_trust(TRUST_EXTERNAL_MESSAGE):
        with pytest.raises(PermissionError):
            git_control({"action": "status", "path": str(temp_repo)})

        with pytest.raises(PermissionError):
            github_control({"action": "repo_view", "path": str(temp_repo)})


def test_git_init_and_status(temp_repo):
    """Git init creates repo and status reports branch."""
    with with_trust(TRUST_LOCAL_OWNER):
        res = git_control({"action": "status", "path": str(temp_repo)})
        assert res.status == "success"
        assert "main" in res.data.get("stdout", "")


def test_git_stage_and_commit(temp_repo):
    """Create file, stage, and commit with message."""
    test_file = temp_repo / "README.md"
    test_file.write_text("# Auto Studio\nTesting git automation.", encoding="utf-8")

    with with_trust(TRUST_LOCAL_OWNER):
        # Stage explicit file
        stage_res = git_control({"action": "stage", "path": str(temp_repo), "paths": ["README.md"]})
        assert stage_res.status == "success"

        # Commit
        commit_res = git_control({"action": "commit", "path": str(temp_repo), "message": "feat: initial commit"})
        assert commit_res.status == "success"
        assert "commit_sha" in commit_res.data

        # Log
        log_res = git_control({"action": "log", "path": str(temp_repo)})
        assert log_res.status == "success"
        assert "feat: initial commit" in log_res.data.get("stdout", "")


def test_git_secret_blocking(temp_repo):
    """Secret files and tokens must be blocked from staging and committing."""
    secret_file = temp_repo / ".env"
    secret_file.write_text("API_KEY=AIzaSyD-dummy-key-123456789012345", encoding="utf-8")

    with with_trust(TRUST_LOCAL_OWNER):
        # Staging .env must fail with refusal
        stage_res = git_control({"action": "stage", "path": str(temp_repo), "paths": [".env"]})
        assert stage_res.status == "failed"
        assert "Refusing to stage private file" in stage_res.summary


def test_git_branch_operations(temp_repo):
    """Branch creation, switching, and deletion."""
    test_file = temp_repo / "main.txt"
    test_file.write_text("base", encoding="utf-8")

    with with_trust(TRUST_LOCAL_OWNER):
        git_control({"action": "stage", "path": str(temp_repo)})
        git_control({"action": "commit", "path": str(temp_repo), "message": "base commit"})

        # Create and checkout feature branch
        create_res = git_control({"action": "create_branch", "path": str(temp_repo), "branch": "feature-test"})
        assert create_res.status == "success"

        branches_res = git_control({"action": "branches", "path": str(temp_repo)})
        assert branches_res.status == "success"
        assert "feature-test" in branches_res.data.get("stdout", "")

        # Switch back to main
        checkout_res = git_control({"action": "checkout", "path": str(temp_repo), "branch": "main"})
        assert checkout_res.status == "success"

        # Delete feature branch
        del_res = git_control({"action": "delete_branch", "path": str(temp_repo), "branch": "feature-test"})
        assert del_res.status == "success"


def test_git_remote_management(temp_repo):
    """Adding, setting, and removing remotes."""
    with with_trust(TRUST_LOCAL_OWNER):
        add_res = git_control({
            "action": "add_remote",
            "path": str(temp_repo),
            "remote": "origin",
            "url": "https://github.com/sajancodes/auto-studio.git"
        })
        assert add_res.status == "success"

        remotes_res = git_control({"action": "remote", "path": str(temp_repo)})
        assert remotes_res.status == "success"
        assert "https://github.com/sajancodes/auto-studio.git" in remotes_res.data.get("stdout", "")

        set_res = git_control({
            "action": "set_remote",
            "path": str(temp_repo),
            "remote": "origin",
            "url": "https://github.com/sajancodes/new-auto-studio.git"
        })
        assert set_res.status == "success"

        rem_res = git_control({"action": "remove_remote", "path": str(temp_repo), "remote": "origin"})
        assert rem_res.status == "success"


def test_git_arbitrary_command_execution(temp_repo):
    """Run arbitrary git command with action='command'."""
    with with_trust(TRUST_LOCAL_OWNER):
        res = git_control({
            "action": "command",
            "path": str(temp_repo),
            "command": "version"
        })
        assert res.status == "success"
        assert "git version" in res.data.get("stdout", "").lower()


@pytest.fixture
def mock_gh_discovery(monkeypatch):
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda command, *args, **kwargs:
                        "gh" if command == "gh" else which(command, *args, **kwargs))


def test_create_repo_github(temp_repo, mock_gh_discovery):
    """Create GitHub repository action invokes gh CLI with proper arguments."""
    with with_trust(TRUST_LOCAL_OWNER):
        mock_result = MagicMock()
        mock_result.status = "success"
        mock_result.summary = "Command completed."
        mock_result.data = {"stdout": "https://github.com/sajancodes/auto-studio\n", "exit_code": 0}
        mock_result.evidence = []

        with patch("core.git_utils.sessions.run_argv", return_value=mock_result) as mock_run:
            with patch("actions.browser_control.browser_control", return_value="opened"):
                res = git_control({
                    "action": "create_repo",
                    "path": str(temp_repo),
                    "name": "auto studio",
                    "visibility": "public",
                    "add_readme": True,
                    "open_in_browser": True
                })

                assert res.status == "success"
                assert res.data["repo_name"] == "auto-studio"
                assert res.data["visibility"] == "public"
                assert "auto-studio" in res.summary

                # Verify gh repo create was invoked
                called_argvs = [call_args[0][0] for call_args in mock_run.call_args_list]
                assert any("repo" in argv and "create" in argv and "auto-studio" in argv for argv in called_argvs)


def test_github_control_tool_dispatch(temp_repo, mock_gh_discovery):
    """github_control dedicated action properly dispatches to create_repo and gh_command."""
    with with_trust(TRUST_LOCAL_OWNER):
        mock_result = MagicMock()
        mock_result.status = "success"
        mock_result.summary = "Command completed."
        mock_result.data = {"stdout": "https://github.com/sajancodes/auto-studio\n", "exit_code": 0}
        mock_result.evidence = []

        with patch("core.git_utils.sessions.run_argv", return_value=mock_result):
            with patch("actions.browser_control.browser_control", return_value="opened"):
                res = github_control({
                    "action": "create_repo",
                    "path": str(temp_repo),
                    "name": "auto studio",
                    "visibility": "public"
                })
                assert res.status == "success"
                assert res.data["repo_name"] == "auto-studio"


def test_tool_routing_includes_git_and_github():
    """ToolRouter routes git_control and github_control for git and github requests."""
    router = ToolRouter()
    decls = [GIT_TOOL, GITHUB_TOOL]

    # Query with git
    res_git = router.route("Create a public Git repo called auto studio and open it on my GitHub", decls)
    names = [d["name"] for d in res_git.declarations]
    assert "git_control" in names
    assert "github_control" in names

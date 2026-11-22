"""Structured Git and GitHub operations for Zaya."""
from __future__ import annotations

from core.execution_policy import require_owner
from core.git_utils import GitRepo
from core.tool_result import ToolResult


def git_control(parameters: dict, **_kwargs) -> ToolResult:
    require_owner()
    action = parameters.get('action', 'repo_info')
    path = parameters.get('path', '.')
    must_exist = action not in {
        'init', 'clone', 'create_repo', 'gh_create_repo', 'gh_command',
        'gh_repo_list', 'gh_repo_view', 'open_github'
    }
    create_if_missing = action in {'init', 'create_repo', 'gh_create_repo'}
    try:
        repo = GitRepo(path, must_exist=must_exist, create_if_missing=create_if_missing)
        return repo.operate(action, parameters)
    except (ValueError, RuntimeError, OSError) as error:
        return ToolResult('failed', str(error))


TOOL = {
    'name': 'git_control',
    'description': (
        'Execute full Git commands and GitHub actions. Initialize repositories, create public or private GitHub repos '
        'using gh CLI, clone, inspect status and diffs, stage files safely, commit, push, pull, switch branches, '
        'manage remotes, stash, tag, merge, rebase, open on GitHub, and run arbitrary git or gh commands. '
        'Always speak a concise status report upon completing Git actions (pull, push, commit, merge, checkout) so the owner knows the outcome.'
    ),
    'parameters': {
        'type': 'OBJECT',
        'properties': {
            'action': {
                'type': 'STRING',
                'enum': [
                    'repo_info', 'status', 'diff', 'diff_staged', 'branches',
                    'checkout', 'create_branch', 'delete_branch', 'rename_branch',
                    'fetch', 'pull', 'stage', 'unstage', 'restore', 'commit', 'push',
                    'log', 'show', 'blame', 'remote', 'add_remote', 'set_remote', 'remove_remote',
                    'open_remote', 'open_github', 'verify_push',
                    'init', 'clone', 'create_repo', 'stash', 'tag', 'merge', 'rebase', 'cherry_pick', 'config',
                    'command', 'run', 'gh_command', 'gh_repo_view', 'gh_repo_list', 'gh_pr_list', 'gh_issue_list'
                ],
                'description': 'The Git or GitHub action to execute.'
            },
            'path': {'type': 'STRING', 'description': 'Repository directory or target path.'},
            'name': {'type': 'STRING', 'description': 'Repository name or project identifier.'},
            'visibility': {'type': 'STRING', 'enum': ['public', 'private', 'internal'], 'description': 'Repository visibility on GitHub (default: public).'},
            'description': {'type': 'STRING', 'description': 'Description for GitHub repository, commit, or stash.'},
            'branch': {'type': 'STRING', 'description': 'Branch name to switch, create, delete, merge, or push.'},
            'remote': {'type': 'STRING', 'description': 'Remote name (e.g. origin).'},
            'url': {'type': 'STRING', 'description': 'Remote or clone URL.'},
            'paths': {'type': 'ARRAY', 'items': {'type': 'STRING'}, 'description': 'Explicit file paths for staging, unstaging, or diff.'},
            'message': {'type': 'STRING', 'description': 'Commit, merge, or stash message.'},
            'command': {'type': 'STRING', 'description': 'Exact git or gh command arguments to execute (for command, run, or gh_command).'},
            'args': {'type': 'ARRAY', 'items': {'type': 'STRING'}, 'description': 'Command arguments list.'},
            'subcommand': {'type': 'STRING', 'description': 'Subcommand for stash, tag, or config.'},
            'key': {'type': 'STRING', 'description': 'Git config key.'},
            'value': {'type': 'STRING', 'description': 'Git config value.'},
            'revision': {'type': 'STRING', 'description': 'Commit SHA or revision for show or cherry-pick.'},
            'add_readme': {'type': 'BOOLEAN', 'description': 'Whether to add a README on GitHub repo creation.'},
            'clone': {'type': 'BOOLEAN', 'description': 'Whether to clone the new repo locally.'},
            'push': {'type': 'BOOLEAN', 'description': 'Whether to push local commits to new remote repo.'},
            'open_in_browser': {'type': 'BOOLEAN', 'description': 'Whether to open repository in browser on GitHub.'},
            'force': {'type': 'BOOLEAN', 'description': 'Force flag for branch deletion or push.'}
        }
    },
    'handler': git_control
}

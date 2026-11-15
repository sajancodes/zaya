"""GitHub repository actions and GitHub CLI integration for Zaya."""
from __future__ import annotations

from core.execution_policy import require_owner
from core.git_utils import GitRepo
from core.tool_result import ToolResult


def github_control(parameters: dict, **_kwargs) -> ToolResult:
    require_owner()
    action = parameters.get('action', 'repo_view')
    path = parameters.get('path', '.')
    must_exist = action not in {
        'create_repo', 'clone', 'repo_list', 'open_github', 'gh_command', 'pr_list', 'issue_list'
    }
    create_if_missing = action in {'create_repo'}
    try:
        repo = GitRepo(path, must_exist=must_exist, create_if_missing=create_if_missing)
        op_map = {
            'create_repo': 'create_repo',
            'clone': 'clone',
            'open_github': 'open_github',
            'repo_view': 'gh_repo_view',
            'repo_list': 'gh_repo_list',
            'pr_list': 'gh_pr_list',
            'issue_list': 'gh_issue_list',
            'gh_command': 'gh_command',
        }
        op = op_map.get(action, action)
        return repo.operate(op, parameters)
    except (ValueError, RuntimeError, OSError) as error:
        return ToolResult('failed', str(error))


TOOL = {
    'name': 'github_control',
    'description': (
        'Manage GitHub repositories and operations using authenticated GitHub CLI. '
        'Create public or private repositories, clone, open in browser, list or view repositories, '
        'inspect pull requests and issues, and run gh CLI commands.'
    ),
    'parameters': {
        'type': 'OBJECT',
        'properties': {
            'action': {
                'type': 'STRING',
                'enum': [
                    'create_repo', 'open_github', 'clone', 'repo_view',
                    'repo_list', 'pr_list', 'issue_list', 'gh_command'
                ],
                'description': 'GitHub action to execute.'
            },
            'name': {'type': 'STRING', 'description': 'Repository name (e.g. auto-studio).'},
            'visibility': {'type': 'STRING', 'enum': ['public', 'private', 'internal'], 'description': 'Repository visibility (default: public).'},
            'description': {'type': 'STRING', 'description': 'Repository description.'},
            'path': {'type': 'STRING', 'description': 'Target local directory path.'},
            'url': {'type': 'STRING', 'description': 'GitHub repository URL.'},
            'add_readme': {'type': 'BOOLEAN', 'description': 'Add README.md when creating repository.'},
            'clone': {'type': 'BOOLEAN', 'description': 'Clone locally after creation.'},
            'push': {'type': 'BOOLEAN', 'description': 'Push local commits to new remote repo.'},
            'open_in_browser': {'type': 'BOOLEAN', 'description': 'Open repository in browser upon creation.'},
            'command': {'type': 'STRING', 'description': 'Raw gh command string.'},
            'owner': {'type': 'STRING', 'description': 'GitHub username or organization.'},
            'limit': {'type': 'INTEGER', 'description': 'Maximum items to list.'}
        }
    },
    'handler': github_control
}

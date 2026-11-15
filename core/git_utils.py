"""Structured Git and GitHub operations with explicit paths, secret scrubbing and verified remote heads."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

from core.execution_policy import require_owner
from core.shell_session import sessions, split_command
from core.tool_result import ToolResult

SECRET_PATH = re.compile(
    r'(?i)(^|/)(\.env(?:\..*)?|api_keys\.json|.*(?:credentials|client_secret|token).*\.json|'
    r'.*\.(?:key|pem)|long_term\.json|.*\.db(?:-wal|-shm)?|(?:certs|whatsapp_web|hermes|sessions)(?:/|$))'
)
SECRET_CONTENT = re.compile(
    r'(?:AIza[\w-]{30,}|gh[pousr]_[\w]{30,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)'
)


def resolve_repo(path: str = '.', must_exist: bool = True, create_if_missing: bool = False) -> Path:
    """Resolve repository path with optional initialization and project index lookup."""
    raw = str(path or '.').strip()
    candidate = Path(raw).expanduser()

    if not candidate.is_absolute() and raw in {'.', '', './'}:
        candidate = Path.cwd()
    elif not candidate.is_dir():
        try:
            from memory.project_index import resolve_project
            candidate = resolve_project(raw)
        except Exception:
            if not candidate.is_absolute():
                candidate = (Path.cwd() / raw).resolve()
    else:
        candidate = candidate.resolve()

    if create_if_missing and not candidate.is_dir():
        candidate.mkdir(parents=True, exist_ok=True)

    if must_exist:
        git_bin = shutil.which('git') or 'git'
        result = sessions.run_argv([git_bin, 'rev-parse', '--show-toplevel'], candidate.resolve(), timeout=15)
        if result.status != 'success':
            raise ValueError(f'Not a Git repository: {candidate}')
        return Path(result.data['stdout'].strip()).resolve()

    return candidate.resolve()


class GitRepo:
    def __init__(self, path: str | Path = '.', must_exist: bool = True, create_if_missing: bool = False) -> None:
        self.path = resolve_repo(str(path), must_exist=must_exist, create_if_missing=create_if_missing)

    def run(self, *args: str, timeout: int = 60) -> ToolResult:
        git_bin = shutil.which('git') or 'git'
        return sessions.run_argv([git_bin, *args], self.path, timeout)

    def run_gh(self, *args: str, timeout: int = 120) -> ToolResult:
        gh_bin = shutil.which('gh') or 'gh'
        return sessions.run_argv([gh_bin, *args], self.path, timeout)

    def text(self, *args: str) -> str:
        result = self.run(*args)
        if result.status != 'success':
            raise RuntimeError(result.data.get('stderr') or result.summary)
        return result.data['stdout'].strip()

    def text_gh(self, *args: str) -> str:
        result = self.run_gh(*args)
        if result.status != 'success':
            raise RuntimeError(result.data.get('stderr') or result.summary)
        return result.data['stdout'].strip()

    def branch(self, name: str) -> str:
        if not name or name.startswith('-') or self.run('check-ref-format', '--branch', name).status != 'success':
            raise ValueError('Invalid branch name.')
        return name

    def safe_paths(self, paths: list[str] | None = None) -> list[str]:
        if not paths or paths == ['.'] or paths == ['*'] or paths == ['all']:
            # Auto-discover safe modified/untracked files
            raw = self.text('ls-files', '-z', '--modified', '--others', '--exclude-standard')
            candidates = [p for p in raw.split('\0') if p]
            if not candidates:
                return []
            checked = []
            for name in candidates:
                if SECRET_PATH.search(name):
                    continue
                file = self.path / name
                if file.is_symlink():
                    continue
                if file.is_file() and file.stat().st_size < 2_000_000:
                    try:
                        if SECRET_CONTENT.search(file.read_text(encoding='utf-8', errors='ignore')):
                            continue
                    except Exception:
                        pass
                checked.append(name)
            return checked

        checked = []
        for value in paths:
            path = (self.path / value).resolve()
            if not path.is_relative_to(self.path) or value.startswith('-') or any(c in value for c in '*?['):
                raise ValueError('Paths must be explicit and inside the repository.')
            checked.append(path.relative_to(self.path).as_posix())
        candidates = self.text('ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', *checked).split('\0')
        for name in filter(None, candidates):
            if SECRET_PATH.search(name):
                raise ValueError(f'Refusing to stage private file: {name}')
            file = self.path / name
            if file.is_symlink():
                raise ValueError(f'Inspect symbolic link manually: {name}')
            if file.is_file() and file.stat().st_size < 2_000_000:
                if SECRET_CONTENT.search(file.read_text(encoding='utf-8', errors='ignore')):
                    raise ValueError(f'Possible secret in {name}; inspect before staging.')
        return checked

    def verify_push(self, remote: str = 'origin', branch: str | None = None) -> ToolResult:
        if not re.fullmatch(r'[\w.-]+', remote) or remote.startswith('-'):
            raise ValueError('Use a configured remote name.')
        branch = self.branch(branch or self.text('symbolic-ref', '--short', 'HEAD'))
        head = self.text('rev-parse', 'HEAD')
        result = self.run('ls-remote', '--exit-code', remote, f'refs/heads/{branch}')
        if result.status != 'success':
            return ToolResult(
                'partial',
                'Remote verification could not be completed.',
                result.data,
                [{'local_sha': head, 'remote_verified': False}]
            )
        remote_sha = result.data['stdout'].split()[0] if result.data['stdout'].split() else None
        ok = head == remote_sha
        return ToolResult(
            'success' if ok else 'failed',
            'Remote branch matches local HEAD.' if ok else 'Remote branch does not match local HEAD.',
            {'branch': branch, 'remote': remote, 'local_sha': head, 'remote_sha': remote_sha},
            [{'local_sha': head, 'remote_sha': remote_sha, 'match': ok}]
        )

    def operate(self, operation: str, parameters: dict[str, Any]) -> ToolResult:
        require_owner()
        branch = parameters.get('branch')
        remote = parameters.get('remote', 'origin')

        # Read-only standard queries
        readonly = {
            'repo_info': ('status', '--porcelain=v1', '-b'),
            'status': ('status', '--porcelain=v1', '-b'),
            'diff': ('diff', '--no-ext-diff'),
            'diff_staged': ('diff', '--cached', '--no-ext-diff'),
            'branches': ('branch', '-avv'),
            'remote': ('remote', '-v'),
        }
        if operation in readonly:
            result = self.run(*readonly[operation])
            result.side_effect = False
            return result

        # Repository initialization
        if operation == 'init':
            branch_name = parameters.get('branch', 'main')
            if not self.path.is_dir():
                self.path.mkdir(parents=True, exist_ok=True)
            result = self.run('init', '-b', self.branch(branch_name))
            if result.status == 'success':
                try:
                    from memory.project_index import register_project
                    register_project(str(self.path), self.path.name)
                except Exception:
                    pass
                result.summary = f'Initialized empty Git repository at {self.path} (branch: {branch_name}).'
            return result

        # Clone repository
        if operation == 'clone':
            url = parameters.get('url') or parameters.get('remote_url') or parameters.get('source')
            if not url:
                raise ValueError('A repository URL or source name is required for clone.')
            target_name = parameters.get('target_path') or parameters.get('name')
            branch_name = parameters.get('branch')
            git_bin = shutil.which('git') or 'git'
            clone_args = [git_bin, 'clone']
            if branch_name:
                clone_args.extend(['-b', self.branch(branch_name)])
            clone_args.extend(['--', str(url)])
            if target_name:
                clone_args.append(str(target_name))
            result = sessions.run_argv(clone_args, self.path, timeout=180)
            if result.status == 'success':
                cloned_dir = (self.path / target_name).resolve() if target_name else (self.path / Path(url).stem).resolve()
                if cloned_dir.is_dir():
                    try:
                        from memory.project_index import register_project
                        register_project(str(cloned_dir), cloned_dir.name)
                    except Exception:
                        pass
                result.summary = f'Cloned repository {url} successfully.'
            return result

        # GitHub repository creation via gh CLI
        if operation in {'create_repo', 'gh_create_repo'}:
            name = str(parameters.get('name') or self.path.name).strip()
            clean_name = re.sub(r'[^a-zA-Z0-9._-]+', '-', name).strip('-')
            if not clean_name:
                raise ValueError('A valid repository name is required.')

            visibility = str(parameters.get('visibility', 'public')).strip().lower()
            if visibility not in {'public', 'private', 'internal'}:
                visibility = 'public'
            description = str(parameters.get('description', '')).strip()
            clone = bool(parameters.get('clone', False))
            add_readme = parameters.get('add_readme')
            source = parameters.get('source')
            push = bool(parameters.get('push', False))
            open_browser = parameters.get('open_in_browser', True)

            gh_bin = shutil.which('gh')
            if not gh_bin:
                return ToolResult('failed', 'GitHub CLI (gh) is not installed or available on PATH.')

            gh_args = ['repo', 'create', clean_name, f'--{visibility}']
            if description:
                gh_args.extend(['--description', description])
            if source:
                gh_args.extend(['--source', str(source)])
            elif (self.path / '.git').is_dir() and not clone:
                gh_args.extend(['--source', str(self.path)])
            elif add_readme is not False and not clone:
                gh_args.append('--add-readme')

            if push:
                gh_args.append('--push')
            if clone:
                gh_args.append('--clone')

            result = sessions.run_argv([gh_bin, *gh_args], self.path, timeout=120)
            if result.status != 'success':
                return result

            web_url = f'https://github.com/sajancodes/{clean_name}'
            try:
                view_res = sessions.run_argv([gh_bin, 'repo', 'view', clean_name, '--json', 'url', '-q', '.url'], self.path, timeout=15)
                if view_res.status == 'success' and view_res.data.get('stdout', '').strip().startswith('http'):
                    web_url = view_res.data['stdout'].strip()
            except Exception:
                pass

            opened = False
            if open_browser:
                try:
                    from core.site_registry import normalize_git_remote
                    from actions.browser_control import browser_control
                    norm_url = normalize_git_remote(web_url)
                    browser_control({'action': 'go_to', 'url': norm_url, 'mode': 'native'}, None)
                    opened = True
                except Exception:
                    try:
                        import webbrowser
                        webbrowser.open(web_url)
                        opened = True
                    except Exception:
                        pass

            try:
                from memory.project_index import register_project
                register_project(str(self.path), clean_name)
            except Exception:
                pass

            summary = f"Created {visibility} GitHub repository '{clean_name}' successfully."
            if opened:
                summary += f" Opened at {web_url}"
            result.status = 'success'
            result.summary = summary
            result.data.update({
                'repo_name': clean_name,
                'visibility': visibility,
                'url': web_url,
                'opened_in_browser': opened,
            })
            result.evidence.append({'repo': clean_name, 'url': web_url, 'created': True, 'opened': opened})
            return result

        # Log & Show & Blame
        if operation == 'log':
            limit = str(parameters.get('limit', 10))
            args = ['log', f'-{limit}']
            if parameters.get('oneline', True):
                args.append('--oneline')
            if parameters.get('stat'):
                args.append('--stat')
            if parameters.get('graph'):
                args.append('--graph')
            res = self.run(*args)
            res.side_effect = False
            return res

        if operation == 'show':
            target = str(parameters.get('revision') or parameters.get('commit') or 'HEAD')
            res = self.run('show', target)
            res.side_effect = False
            return res

        if operation == 'blame':
            file_path = str(parameters.get('path') or (parameters.get('paths', [''])[0]))
            if not file_path:
                raise ValueError('A file path is required for blame.')
            res = self.run('blame', file_path)
            res.side_effect = False
            return res

        # Branch management
        if operation in {'checkout', 'switch'}:
            target_branch = self.branch(branch or parameters.get('target', ''))
            return self.run('switch', target_branch)

        if operation == 'create_branch':
            target_branch = self.branch(branch or parameters.get('name', ''))
            start_point = parameters.get('start_point')
            args = ['switch', '-c', target_branch]
            if start_point:
                args.append(str(start_point))
            return self.run(*args)

        if operation == 'delete_branch':
            target_branch = self.branch(branch or parameters.get('name', ''))
            flag = '-D' if parameters.get('force') else '-d'
            return self.run('branch', flag, target_branch)

        if operation == 'rename_branch':
            new_name = self.branch(parameters.get('new_name') or parameters.get('name') or branch or '')
            return self.run('branch', '-m', new_name)

        # Remote management
        if operation == 'add_remote':
            remote_name = str(remote or 'origin')
            url = parameters.get('url')
            if not url:
                raise ValueError('A URL is required for add_remote.')
            return self.run('remote', 'add', remote_name, str(url))

        if operation == 'set_remote':
            remote_name = str(remote or 'origin')
            url = parameters.get('url')
            if not url:
                raise ValueError('A URL is required for set_remote.')
            return self.run('remote', 'set-url', remote_name, str(url))

        if operation == 'remove_remote':
            remote_name = str(remote or 'origin')
            return self.run('remote', 'remove', remote_name)

        # Network and sync operations
        if operation in {'fetch', 'pull', 'push', 'verify_push'}:
            if not re.fullmatch(r'[\w.-]+', remote) or remote.startswith('-'):
                raise ValueError('Use a configured remote name.')
            if operation == 'verify_push':
                return self.verify_push(remote, branch)
            if operation == 'fetch':
                args = ['fetch', remote]
                if parameters.get('prune'):
                    args.append('--prune')
                return self.run(*args)
            if operation == 'pull':
                pull_args = ['pull']
                if parameters.get('rebase'):
                    pull_args.append('--rebase')
                else:
                    pull_args.append('--ff-only')
                pull_args.extend([remote, self.branch(branch or self.text('symbolic-ref', '--short', 'HEAD'))])
                return self.run(*pull_args)

            active = self.text('symbolic-ref', '--short', 'HEAD')
            if branch and branch != active:
                raise ValueError('Push verifies the checked-out branch; switch branches first.')
            result = self.run('push', '-u', remote, self.branch(active), timeout=120)
            if result.status != 'success':
                return result
            verified = self.verify_push(remote, active)
            verified.side_effect = True
            verified.evidence.insert(0, {'push_exit_code': 0})
            return verified

        # Staging & Worktree
        if operation == 'stage':
            paths = self.safe_paths(parameters.get('paths'))
            if not paths:
                return ToolResult('success', 'No modified or untracked files to stage.', {'staged': []})
            result = self.run('add', '--', *paths)
            if result.status == 'success':
                result.data['staged_diff'] = self.text('diff', '--cached', '--stat')
                result.data['staged_paths'] = paths
            return result

        if operation == 'unstage':
            paths = parameters.get('paths', [])
            if not paths:
                return self.run('restore', '--staged', '.')
            return self.run('restore', '--staged', '--', *self.safe_paths(paths))

        if operation in {'restore', 'discard'}:
            paths = parameters.get('paths', [])
            if not paths:
                raise ValueError('Specify files to restore.')
            return self.run('restore', '--', *self.safe_paths(paths))

        # Commits
        if operation == 'commit':
            message = str(parameters.get('message', '')).strip()
            if not message:
                raise ValueError('A commit message is required.')
            names = self.text('diff', '--cached', '--name-only', '-z').split('\0')
            if not any(names):
                return ToolResult('failed', 'There are no staged changes to commit.')
            for name in filter(None, names):
                if SECRET_PATH.search(name):
                    raise ValueError(f'Private file in index: {name}')
                blob = self.run('show', f':{name}')
                if blob.status == 'success' and SECRET_CONTENT.search(blob.data['stdout']):
                    raise ValueError(f'Possible secret in staged file: {name}')
            check = self.run('diff', '--cached', '--check')
            if check.status != 'success':
                return check
            commit_args = ['commit', '-m', message]
            if parameters.get('amend'):
                commit_args.insert(1, '--amend')
            result = self.run(*commit_args)
            if result.status == 'success':
                head_sha = self.text('rev-parse', 'HEAD')
                result.evidence.append({'commit_sha': head_sha})
                result.data['commit_sha'] = head_sha
            return result

        # Stashing
        if operation == 'stash':
            sub = str(parameters.get('subcommand', 'push')).strip().lower()
            if sub == 'list':
                res = self.run('stash', 'list')
                res.side_effect = False
                return res
            if sub in {'pop', 'apply', 'drop'}:
                return self.run('stash', sub)
            if sub == 'show':
                res = self.run('stash', 'show', '-p')
                res.side_effect = False
                return res
            stash_args = ['stash', 'push']
            msg = parameters.get('message')
            if msg:
                stash_args.extend(['-m', str(msg)])
            return self.run(*stash_args)

        # Tags
        if operation == 'tag':
            sub = str(parameters.get('subcommand', 'list')).strip().lower()
            tag_name = parameters.get('tag') or parameters.get('name')
            if sub == 'list' or not tag_name:
                res = self.run('tag', '-l')
                res.side_effect = False
                return res
            if sub == 'delete':
                return self.run('tag', '-d', str(tag_name))
            tag_args = ['tag']
            msg = parameters.get('message')
            if msg:
                tag_args.extend(['-a', str(tag_name), '-m', str(msg)])
            else:
                tag_args.append(str(tag_name))
            return self.run(*tag_args)

        # Merge, Rebase, Cherry-pick
        if operation == 'merge':
            target_branch = self.branch(branch or parameters.get('target', ''))
            merge_args = ['merge', target_branch]
            msg = parameters.get('message')
            if msg:
                merge_args.extend(['-m', str(msg)])
            return self.run(*merge_args)

        if operation == 'rebase':
            if parameters.get('abort'):
                return self.run('rebase', '--abort')
            if parameters.get('continue'):
                return self.run('rebase', '--continue')
            target_branch = self.branch(branch or parameters.get('target', ''))
            return self.run('rebase', target_branch)

        if operation == 'cherry_pick':
            rev = parameters.get('revision') or parameters.get('commit')
            if not rev:
                raise ValueError('A commit revision is required for cherry_pick.')
            return self.run('cherry-pick', str(rev))

        # Git Config
        if operation == 'config':
            key = parameters.get('key')
            val = parameters.get('value')
            scope = ['--global'] if parameters.get('global_config') else ['--local']
            if not key:
                res = self.run('config', *scope, '--list')
                res.side_effect = False
                return res
            if val is not None:
                return self.run('config', *scope, str(key), str(val))
            res = self.run('config', *scope, '--get', str(key))
            res.side_effect = False
            return res

        # Arbitrary Git command access
        if operation in {'command', 'run'}:
            cmd = parameters.get('command') or ''
            args = parameters.get('args')
            if args and isinstance(args, list):
                argv = [str(a) for a in args]
            elif cmd:
                argv = split_command(cmd)
                if argv and argv[0].lower() == 'git':
                    argv = argv[1:]
            else:
                raise ValueError('Specify a git command or args list to execute.')
            if not argv:
                raise ValueError('Empty git command.')
            return self.run(*argv)

        # Arbitrary GitHub CLI command access
        if operation == 'gh_command':
            gh_bin = shutil.which('gh')
            if not gh_bin:
                return ToolResult('failed', 'GitHub CLI (gh) is not installed.')
            cmd = parameters.get('command') or ''
            args = parameters.get('args')
            if args and isinstance(args, list):
                argv = [str(a) for a in args]
            elif cmd:
                argv = split_command(cmd)
                if argv and argv[0].lower() == 'gh':
                    argv = argv[1:]
            else:
                raise ValueError('Specify a gh command or args list to execute.')
            if not argv:
                raise ValueError('Empty gh command.')
            return self.run_gh(*argv)

        # GitHub helpers
        if operation == 'gh_repo_view':
            target_name = parameters.get('name')
            web = parameters.get('web') or parameters.get('open_in_browser')
            gh_args = ['repo', 'view']
            if target_name:
                gh_args.append(str(target_name))
            if web:
                gh_args.append('--web')
            return self.run_gh(*gh_args)

        if operation == 'gh_repo_list':
            owner = parameters.get('owner')
            limit = str(parameters.get('limit', 10))
            gh_args = ['repo', 'list']
            if owner:
                gh_args.append(str(owner))
            gh_args.extend(['--limit', limit])
            return self.run_gh(*gh_args)

        if operation == 'gh_pr_list':
            limit = str(parameters.get('limit', 10))
            return self.run_gh('pr', 'list', '--limit', limit)

        if operation == 'gh_issue_list':
            limit = str(parameters.get('limit', 10))
            return self.run_gh('issue', 'list', '--limit', limit)

        # Open in browser
        if operation in {'open_remote', 'open_github'}:
            url = parameters.get('url')
            if not url:
                try:
                    url = self.text('remote', 'get-url', remote)
                except Exception:
                    repo_name = parameters.get('name') or self.path.name
                    url = f'https://github.com/sajancodes/{repo_name}'
            from core.site_registry import normalize_git_remote
            from actions.browser_control import browser_control
            try:
                norm_url = normalize_git_remote(url)
                return browser_control({'action': 'go_to', 'url': norm_url, 'mode': 'native'}, None)
            except Exception:
                import webbrowser
                webbrowser.open(url)
                return ToolResult('success', f'Opened {url} in browser.')

        raise ValueError(f'Unsupported Git operation: {operation}')

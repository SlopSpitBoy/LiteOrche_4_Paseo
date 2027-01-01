"""Isolated worktree snapshots, conflict previews and approval-gated changes."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .platform_compat import (acquire_lock, clean_env, merge_env,
                              resolve_safe_executable, run_process_group)
from .runtime import RETRY_WITH_APPROVAL, TERMINAL_STATES, WorkerStore, runtime_root

DEFAULT_MAX_PARALLEL = 3


class WorktreeError(RuntimeError):
    pass


def _git(root, *args, env=None, data=None, allowed=(0,)):
    # Never inherit a caller's index, repository selection or object store.
    variables = clean_env()
    variables = merge_env(variables, {'GIT_OPTIONAL_LOCKS': '0', 'LC_ALL': 'C'})
    variables = merge_env(variables, env or {})
    try:
        executable = resolve_safe_executable('git', cwd=str(root))
        result = subprocess.run([executable, '-c', 'core.splitIndex=false', *args],
                                cwd=root, env=variables, input=data, capture_output=True)
    except (OSError, ValueError) as exc:
        raise WorktreeError(str(exc)) from exc
    if result.returncode not in allowed:
        message = (result.stderr or result.stdout).decode('utf-8', 'replace').strip()
        raise WorktreeError(f'git {args[0]} failed: {message}')
    return result


def _text(root, *args, **kwargs):
    return _git(root, *args, **kwargs).stdout.decode('utf-8', 'surrogateescape').rstrip('\n')


def _common(root):
    return (Path(root) / _text(root, 'rev-parse', '--git-common-dir')).resolve()


@contextmanager
def repo_lock(repo_root: Path, *, home=None):
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(_common(repo_root))))).hexdigest()
    with acquire_lock(runtime_root(home=home) / 'locks' / f'{key}.lock', blocking=True):
        yield


def git_version(repo_root: Path) -> tuple[int, int, int]:
    version = _text(repo_root, '--version')
    match = re.search(r'(\d+)\.(\d+)\.(\d+)', version)
    if not match:
        raise WorktreeError(f'Unknown Git version: {version}')
    return tuple(map(int, match.groups()))


def supports_merge_tree_write_tree(repo_root: Path) -> bool:
    return git_version(repo_root) >= (2, 38, 0)


def _safe(value):
    name = re.sub(r'[^A-Za-z0-9._-]+', '-', value).strip('-.')
    name = re.sub(r'\.{2,}', '-', name)
    if not name or name.lower().endswith('.lock'):
        raise WorktreeError('Empty or invalid worktree identifier')
    if re.fullmatch(r'CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]', name.split('.')[0], re.I):
        name = '_' + name
    return name


def _base(root, sha):
    if not re.fullmatch(r'[a-fA-F0-9]{4,64}', sha):
        raise WorktreeError('Expected a base commit SHA')
    return _text(root, 'rev-parse', '--verify', sha + '^{commit}')


def create_worktree(repo_root: Path, run_id: str, step_id: str, base_sha: str, *,
                    worktree_root: Path | None = None, branch_prefix: str = 'liteorche',
                    home=None) -> dict:
    run, step = _safe(run_id), _safe(step_id)
    prefix = '/'.join(_safe(part) for part in branch_prefix.split('/'))
    branch = f'{prefix}/{run}/{step}'
    parent = worktree_root or runtime_root(home=home) / 'worktrees'
    path = Path(parent).expanduser().resolve() / run / step
    with repo_lock(repo_root, home=home):
        base = _base(repo_root, base_sha)
        if path.exists() or path.is_symlink():
            raise WorktreeError(f'Worktree path already exists: {path}')
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(repo_root, 'worktree', 'add', '-b', branch, str(path), base)
    return {'step_id': step_id, 'branch': branch, 'path': str(path), 'base_sha': base_sha}


_BLOCKED = {'PATH', 'PATHEXT', 'HOME', 'USERPROFILE', 'SHELL', 'COMSPEC', 'SYSTEMROOT',
            'WINDIR', 'BASH_ENV', 'ENV', 'CDPATH', 'IFS', 'NODE_OPTIONS', 'NODE_PATH',
            'RUBYOPT', 'PERL5OPT', 'PERL5LIB', 'VIRTUAL_ENV', 'XDG_CONFIG_HOME', 'ZDOTDIR'}


def validate_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    # Persist only step overrides, never the parent environment or credentials.
    env = {}
    for key, value in (extra_env or {}).items():
        if (not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)
                or not isinstance(value, str) or '\0' in value or key.upper() in _BLOCKED
                or key.upper().startswith(('GIT_', 'LD_', 'DYLD_', 'PYTHON', 'LITEORCHE_', 'SUDO_'))):
            raise WorktreeError(f'Unsafe environment key or value: {key!r}')
        try:
            key.encode('utf-8')
            value.encode('utf-8')
        except UnicodeEncodeError:
            raise WorktreeError(f'Unsafe environment key or value: {key!r}')
        env[key] = value
    return env


def build_worktree_env(worktree: dict, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    # Persist only step overrides, never the parent environment or credentials.
    env = validate_env(extra_env)
    env.update(LITEORCHE_WORKTREE_DIR=str(worktree['path']),
               LITEORCHE_WORKTREE_BRANCH=worktree['branch'],
               LITEORCHE_BASE_SHA=worktree['base_sha'], LITEORCHE_STEP_ID=worktree['step_id'])
    return env


def run_setup(worktree: dict, setup_cmd: str | list[str] | None, *,
              env: dict[str, str] | None = None, timeout: int = 300) -> dict:
    if not setup_cmd:
        return {'ran': False, 'returncode': 0, 'output': ''}
    injected = build_worktree_env(worktree)
    extra = {key: value for key, value in (env or {}).items() if key not in injected}
    variables = clean_env(overrides=build_worktree_env(worktree, extra))
    try:
        result = run_process_group(setup_cmd, cwd=worktree['path'], env=variables,
                                   timeout=timeout, combine_output=True)
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError(f'Setup timed out after {timeout}s') from exc
    except (OSError, ValueError) as exc:
        raise WorktreeError(f'Setup failed: {exc}') from exc
    if result.returncode:
        raise WorktreeError(f'Setup failed ({result.returncode}): {result.stdout}')
    return {'ran': True, 'returncode': 0, 'output': result.stdout}


def _objects(root, directory):
    objects = directory.resolve() / 'objects'
    real = _common(root) / 'objects'
    if objects.resolve() == real.resolve():
        raise WorktreeError('Temporary object store must be separate from the repository')
    info = objects / 'info'
    info.mkdir(parents=True, exist_ok=True)
    source = real.as_posix()
    if '\n' in source or '\r' in source:
        raise WorktreeError('Invalid alternate object directory')
    (info / 'alternates').write_bytes(os.fsencode(source) + b'\n')
    return {'GIT_OBJECT_DIRECTORY': str(objects)}


def snapshot_worktree_tree(worktree_path: Path, *, temp_dir: Path | None = None) -> str:
    if temp_dir is None:
        with tempfile.TemporaryDirectory() as directory:
            return snapshot_worktree_tree(worktree_path, temp_dir=Path(directory))
    env = _objects(worktree_path, Path(temp_dir))
    # Start from HEAD so tracked files matching ignore rules are still included.
    with tempfile.TemporaryDirectory(dir=temp_dir) as index_dir:
        env['GIT_INDEX_FILE'] = str(Path(index_dir).resolve() / 'index')
        _git(worktree_path, 'read-tree', 'HEAD', env=env)
        _git(worktree_path, 'add', '-A', env=env)
        return _text(worktree_path, 'write-tree', env=env)


def _virtual_commit(root, tree, base, env):
    identity = dict(env)
    for role in ('AUTHOR', 'COMMITTER'):
        identity[f'GIT_{role}_NAME'] = 'Orche-lite'
        identity[f'GIT_{role}_EMAIL'] = 'preview@example.invalid'
    return _text(root, 'commit-tree', tree, '-p', base, '-m', 'Worktree preview', env=identity)


def _merge_pair(root, base, left, right, env):
    options = ['merge-tree', '--write-tree', '--name-only', '-z']
    result = _git(root, *options, '--merge-base=' + base, left, right,
                  env=env, allowed=(0, 1, 129))
    if result.returncode == 129:
        # Early write-tree versions lack --merge-base. Both commits have only base as parent.
        result = _git(root, *options, left, right, env=env, allowed=(0, 1))
    fields = result.stdout.decode('utf-8', 'surrogateescape').split('\0')
    files = []
    for name in fields[1:]:
        if not name:
            break
        files.append(name)
    return fields[0], files, result.returncode == 1


def _predict(root, base_sha, worktrees, directory, fallback):
    base = _base(root, base_sha)
    common = _common(root)
    env = _objects(root, directory)
    snapshots = {}
    conflicts = []
    failed_steps = {}
    for item in worktrees:
        step, path = item['step_id'], Path(item['path'])
        if step in snapshots or step in failed_steps:
            raise WorktreeError(f'Duplicate step: {step}')
        try:
            if _common(path) != common:
                raise WorktreeError(f'Unrelated repository: {step}')
            tree = snapshot_worktree_tree(path, temp_dir=directory)
            names = _text(root, 'diff', '--no-ext-diff', '--no-renames', '--name-only', '-z',
                          base, tree, '--', env=env).split('\0')[:-1]
        except (WorktreeError, OSError) as exc:
            failed_steps[step] = str(exc) or type(exc).__name__
            continue
        snapshots[step] = {'tree_sha': tree, 'changed_files': names,
                           'branch': item['branch'], 'path': str(path)}

    fallback = fallback or not supports_merge_tree_write_tree(root)
    merged = None
    previous = {}
    for step, snapshot in snapshots.items():
        tree = snapshot['tree_sha']
        right = None if fallback else _virtual_commit(root, tree, base, env)
        for other, left in previous.items():
            if fallback:
                files = sorted(set(snapshot['changed_files']) & set(snapshots[other]['changed_files']))
                failed = bool(files)
            else:
                pair_tree, files, failed = _merge_pair(root, base, left, right, env)
            if failed:
                merged = None
                conflicts.append({'steps': [other, step], 'files': files,
                                  'detail': ('Both worktrees changed the same paths.' if fallback
                                             else 'Three-way merge conflict.')})
        # Only combine clean trees. A conflicted merge result contains conflict markers.
        if not fallback and not conflicts:
            if not previous:
                merged = tree
            elif len(previous) == 1:
                merged = pair_tree
            else:
                left = _virtual_commit(root, merged, base, env)
                merged, files, failed = _merge_pair(root, base, left, right, env)
                if failed:
                    merged = None
                    conflicts.append({'steps': [*previous, step], 'files': files,
                                      'detail': 'Combined three-way merge conflict.'})
        previous[step] = right
    result = {'method': 'fallback_overlap' if fallback else 'merge-tree', 'base_sha': base_sha,
              'has_conflicts': bool(conflicts), 'conflicts': conflicts,
              'predicted_tree_sha': merged, 'worktrees': snapshots,
              'warning': 'Only changed path overlap was checked.' if fallback else ''}
    if failed_steps:
        result['failed'] = failed_steps
    return result


def predict_conflicts(repo_root: Path, base_sha: str, worktrees: list[dict], *,
                      force_fallback: bool = False) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        return _predict(repo_root, base_sha, worktrees, Path(directory), force_fallback)


def _selection(state, step_ids, *, merging=False):
    prediction = state.get('prediction') or state
    records = prediction.get('worktrees') or {}
    if isinstance(records, list):
        records = {item['step_id']: item for item in records}
    else:
        records = dict(records)
    if not merging:
        extra = state.get('worktrees') or []
        if isinstance(extra, list):
            for item in extra:
                sid = item.get('step_id')
                if sid and sid not in records:
                    records[sid] = dict(item)
    excluded = set(state.get('cleaned_steps', []))
    if merging:
        excluded.update(state.get('merged_steps', []))
    ids = [sid for sid in records if sid not in excluded] if step_ids is None else step_ids
    if excluded.intersection(ids):
        raise WorktreeError('Worktree step already cleaned or merged')
    if len(set(ids)) != len(ids) or any(step not in records for step in ids):
        raise WorktreeError('Unknown or duplicate worktree step')
    return prediction, [dict(records[step], step_id=step) for step in ids]


def _check_target(root, item):
    path = Path(item['path']).resolve()
    branch = item['branch']
    if (path == Path(root).resolve() or not (path / '.git').is_file()
            or _common(path) != _common(root) or branch.startswith('-')
            or _text(path, 'symbolic-ref', 'HEAD') != 'refs/heads/' + branch):
        raise WorktreeError(f'Invalid worktree or changed branch: {path}')


def _patch(root, base, tree, env):
    return _git(root, 'diff', '--binary', '--full-index', '--no-ext-diff', '--no-textconv',
                '--no-renames', '--src-prefix=a/', '--dst-prefix=b/', base, tree, '--', env=env).stdout


def _moved_message(state, drift, expected, head, conflicts, dirty, step_ids=None, staged=False):
    moved = ' and '.join(name for name in ('HEAD', 'index') if name in drift)
    if moved:
        text = (f'Drift detected, merge refused: the main repository {moved} changed after the worktrees were '
                'predicted, so the prediction no longer applies. Nothing was merged by this command.')
    else:
        text = ('Merge refused: the main repository index has staged changes that are not committed. '
                'Nothing was merged by this command.')
    if 'HEAD' in drift:
        text += f' Expected HEAD {expected[:12]}, found {head[:12]}.'
    # Keep the caller's --step selection so no command merges unapproved steps.
    only = ''.join(f' --step {sid}' for sid in step_ids or ())
    chosen = f' for only the selected steps ({", ".join(step_ids)})' if step_ids else ''
    rerun = (f'`run-parallel --plan PLAN --state NEW_STATE`{chosen} (a new state file and no old --run-id; '
             'workers run again)')
    merged = state.get('merged_steps')
    if merged:
        if drift == ['index'] and not conflicts:
            return (f'{text} Next: save a copy of anything staged that differs from the file on disk, '
                    f'run `git read-tree {state.get("merge_index")}` (files on disk stay), then move away '
                    'new files and restore edited ones until `git status` lists only staged changes, '
                    f'and run `merge --state STATE --approve{only}` again.')
        which = 'selected' if step_ids else 'remaining'
        return (f'{text} Next: review and commit the changes already merged '
                f'({", ".join(merged)}), put only the {which} steps in a new PLAN, then run {rerun}.')
    others = [name for name in drift if name not in ('HEAD', 'index')]
    if others or conflicts:
        detail = ', '.join(others) or 'merge conflicts'
        first = 'commit or move away the staged changes, then ' if staged and not moved else ''
        return f'{text} Also blocking: {detail}. Next: {first}run {rerun}.'
    if not moved:
        return (f'{text} Next: run `git stash push -u`, then `merge --state STATE --approve --commit{only}`, '
                'then `git stash pop --index` (if it reports conflicts, the stash is kept; resolve them by hand).')
    clean = 'commit or move away uncommitted files, then ' if dirty else ''
    return (f'{text} Next: {clean}either run `git switch -c NEW_BRANCH {expected}`, then '
            f'`merge --state STATE --approve --commit{only}`, then switch back and `git merge NEW_BRANCH`; '
            f'or start over on the current HEAD with {rerun}.')


def preview_next(action):
    return (f'NEXT: Run {action} without --approve with the same options and show '
            'the preview to the user before approving.')


def _merge_untracked(root, current):
    touches_workflow = any(name.partition('/')[0].casefold() == 'workflow'
                           for snapshot in current['worktrees'].values()
                           for name in snapshot['changed_files'])
    names = _text(root, 'ls-files', '--others', '--exclude-standard', '-z')
    return [name for name in names.split('\0')
            if name and (touches_workflow or not name.startswith('workflow/'))]


def _preview(root, state, action, targets, approve, save, *, force=False, current=None):
    key = action + '_preview_sha256'
    message = f'{action} preview missing or stale. {preview_next(action)}'
    if approve and not state.get(key):
        raise WorktreeError(message)
    details = [state.get('run_id'), str(root), force, state.get('merged_steps'),
               state.get('cleaned_steps'), state.get('merge_verify_cmd'), state.get('base_sha'),
               state.get('merge_head'), state.get('merge_index'), state.get('merge_verify_timeout')]
    try:
        if action == 'merge':
            details.append([_text(root, 'rev-parse', 'HEAD'), _text(root, 'rev-parse', '--abbrev-ref', 'HEAD'),
                            _text(root, 'status', '--porcelain', '-uno'), _merge_untracked(root, current),
                            current['has_conflicts']])
        for item in targets:
            sid, path = item['step_id'], Path(item['path'])
            _check_target(root, item)
            tree = current['worktrees'][sid]['tree_sha'] if current else snapshot_worktree_tree(path)
            details.append([item, state.get('steps', {}).get(sid, {}).get('status'), tree,
                            _text(path, 'rev-parse', 'HEAD'), _text(path, 'status', '--porcelain', '-uall')])
    except WorktreeError as exc:
        if approve:
            raise WorktreeError(message) from exc
        raise
    digest = hashlib.sha256(json.dumps(details, sort_keys=True, default=str).encode()).hexdigest()
    if approve:
        if digest != state[key]:
            raise WorktreeError(message)
    else:
        state[key] = digest
        save()


def merge_worktrees(repo_root: Path, state: dict, *, approve: bool = False, commit: bool = False,
                    step_ids: list[str] | None = None, save=None, home=None, env=None,
                    require_preview=False) -> dict:
    prediction, plan = _selection(state, step_ids, merging=True)
    for item in plan:
        sid = item['step_id']
        if state.get('steps', {}).get(sid, {}).get('status') != 'DONE':
            raise WorktreeError(f'Only DONE steps can be merged: {sid}')
    if not plan:
        raise WorktreeError('No remaining steps to merge')
    if not prediction.get('worktrees') or 'base_sha' not in prediction or not state.get('prediction'):
        raise WorktreeError('A worktree prediction is required before merging')
    base = prediction['base_sha']
    with (repo_lock(repo_root, home=home) if approve else nullcontext()), tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        drift = []
        head = _text(repo_root, 'rev-parse', 'HEAD')
        expected = state.get('merge_head', _base(repo_root, base))
        if head != expected:
            # Accept only a direct commit of the exact previously staged tree.
            if (not state.get('merged_steps') or
                    _text(repo_root, 'show', '-s', '--format=%P %T', head).split()
                    != [expected, state.get('merge_index')]):
                drift.append('HEAD')
        if state.get('merged_steps'):
            prior = state.get('merge_index')
            if not prior or _git(repo_root, 'diff', '--cached', '--quiet', prior, '--',
                                 allowed=(0, 1)).returncode:
                drift.append('index')
            previous = {name for sid in state['merged_steps']
                        for name in prediction['worktrees'][sid]['changed_files']}
            if any(previous.intersection(item['changed_files']) for item in plan):
                raise WorktreeError('Sequential merges require disjoint files; predict together on a new base')
        for item in plan:
            _check_target(repo_root, item)
        current = _predict(repo_root, base, plan, directory, prediction.get('method') == 'fallback_overlap')
        if current.get('failed'):
            raise WorktreeError('Worktree snapshot failed: ' + ', '.join(sorted(current['failed'])))
        for item in plan:
            step = item['step_id']
            if current['worktrees'][step]['tree_sha'] != item.get('tree_sha'):
                drift.append(step)
        full_plan = len(plan) == len(prediction['worktrees'])
        conflicts = current['has_conflicts'] or (full_plan and bool(prediction.get('has_conflicts')))
        if (full_plan and prediction.get('predicted_tree_sha') and not conflicts
                and current['predicted_tree_sha'] != prediction['predicted_tree_sha']):
            drift.append('predicted_tree_sha')
        result = {'approved': approve, 'applied': False, 'drift': drift,
                  'plan': plan,
                  'has_conflicts': conflicts if approve else bool(current.get('has_conflicts')),
                  'conflicts': list(current.get('conflicts') or []),
                  '_fresh_has_conflicts': bool(current.get('has_conflicts')),
                  '_combined_has_conflicts': conflicts}
        verify = state.get('merge_verify_cmd')
        if verify is not None:
            result['merge_verify_cmd'] = verify
        if (not approve and save) or (approve and require_preview):
            _preview(repo_root, state, 'merge', plan, approve, save, current=current)
        if not approve:
            return result
        dirty = (_git(repo_root, 'diff', '--quiet', '--', allowed=(0, 1)).returncode
                 or _merge_untracked(repo_root, current))
        if not state.get('merged_steps'):
            dirty = dirty or _text(repo_root, 'status', '--porcelain', '-uno')
        if drift or conflicts or dirty:
            message = 'Drift, conflicts or dirty main worktree; predict and approve again'
            staged = (not state.get('merged_steps')
                      and _git(repo_root, 'diff', '--cached', '--quiet', 'HEAD', '--',
                               allowed=(0, 1)).returncode)
            if 'HEAD' in drift or 'index' in drift or staged:
                message = _moved_message(state, drift, expected, head, bool(conflicts), bool(dirty),
                                         step_ids, bool(staged))
            exc = WorktreeError(message)
            exc.drift = list(drift)
            exc.conflicts = list(current.get('conflicts') or [])
            exc.dirty = bool(dirty)
            raise exc
        trees = ([current['predicted_tree_sha']] if current['predicted_tree_sha'] else
                 [record['tree_sha'] for record in current['worktrees'].values()])
        object_env = _objects(repo_root, directory)
        patch = b''.join(_patch(repo_root, base, tree, object_env) for tree in trees)
        if patch:
            _git(repo_root, 'apply', '--index', '--whitespace=nowarn', '-', data=patch)
            result['applied'] = True
        result['merged_steps'] = list(current['worktrees'])
        state['merge_index'] = _text(repo_root, 'write-tree')
        state['merge_head'] = head
        state.setdefault('merged_steps', []).extend(result['merged_steps'])
        if verify is not None:
            from .orchestration import run_verify
            # Checkpoint the applied steps before verification can time out or be interrupted.
            state.update(merge_applied=result['applied'], merge_verified=None, merge_verify_rc=None)
            if save:
                save()
            rc, output = run_verify(verify, repo_root, state.get('merge_verify_timeout', 540), env=env)
            state.update(merge_verified=rc == 0, merge_verify_rc=rc)
            result.update(merge_verified=rc == 0, merge_verify_rc=rc)
            if rc:
                reason = 'timeout' if rc == 124 else f'rc {rc}'
                result.update(ok=False, merge_verify_output=output, error=(
                    f'merge_verify_cmd failed ({reason}). Changes kept; no commit made. '
                    'Next: fix the target repository and rerun merge_verify_cmd there manually '
                    'before committing.'))
                return result
        if commit and patch:
            if save:
                save()
            _git(repo_root, 'commit', '-m', 'Merge worktree changes')
            state['merge_head'] = result['commit_sha'] = _text(repo_root, 'rev-parse', 'HEAD')
        return result


def _merged_copy(root, item, base):
    # A recorded approval alone cannot prove the main copy still exists.
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        tree = snapshot_worktree_tree(Path(item['path']), temp_dir=directory)
        if tree != item.get('tree_sha'):
            return False
        env = _objects(root, directory)
        options = ('--no-renames', '--name-only', '-z')
        changed = _git(root, 'diff', *options, _base(root, base), tree, '--', env=env).stdout
        different = _git(root, 'diff', '--cached', *options, tree, '--', env=env).stdout
        return not set(changed.split(b'\0')[:-1]).intersection(different.split(b'\0'))


def _process_alive(pid):
    if pid is None:
        return False
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return True
    if os.name == 'nt':
        # os.kill(pid, 0) can terminate a Windows process. Query a wait handle instead.
        import ctypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such PID.
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) != 0
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _guard_cleanup(state, step, locks, home=None):
    row = state.get('steps', {}).get(step, {})
    error = f'Worker stop not confirmed: {step}'
    if row.get('status') not in ('DONE', 'FAILED', 'limit'):
        raise WorktreeError(error)
    worker = row.get('worker_id') or row.get('agent_id')
    if not worker:
        if row.get('attempt_id'):
            raise WorktreeError(error)
        return
    if not state.get('run_id'):
        raise WorktreeError(error)
    store = WorkerStore(None, state['run_id'], worker, home=home)
    try:
        # Exclude approval/send and supervisor startup through branch deletion.
        locks.enter_context(acquire_lock(store.worker_dir / 'dispatch.lock'))
        locks.enter_context(acquire_lock(store.lock_path))
        latest = store.read_state()
    except (OSError, ValueError) as exc:
        raise WorktreeError(error) from exc
    if (latest.get('status') not in TERMINAL_STATES or latest['status'] == RETRY_WITH_APPROVAL
            or _process_alive(latest.get('pid'))):
        raise WorktreeError(error)


def _safe_to_remove(root, item, prediction, state):
    step = item['step_id']
    unmerged = _git(root, 'merge-base', '--is-ancestor', 'refs/heads/' + item['branch'],
                    'HEAD', allowed=(0, 1)).returncode
    dirty = _text(item['path'], 'status', '--porcelain', '-uall', '--ignored')
    if unmerged or (dirty and not (
            step in state.get('merged_steps', [])
            and all(line.startswith((' M', ' D', '??')) for line in dirty.splitlines())
            and _merged_copy(root, item, prediction['base_sha']))):
        raise WorktreeError(f'Unmerged changes in worktree: {step}. Inspect them first. '
                            f'Only use clean --step {step} --approve --force to discard them.')
    return bool(dirty)


def clean_worktrees(repo_root: Path, state: dict, *, approve: bool = False, force: bool = False,
                    step_ids: list[str] | None = None, save=None, home=None,
                    require_preview=False) -> dict:
    prediction, targets = _selection(state, step_ids)
    result = {'approved': approve, 'cleaned': False, 'targets': targets}
    if not approve:
        if save:
            _preview(repo_root, state, 'clean', targets, False, save, force=force)
        return result
    with repo_lock(repo_root, home=home), ExitStack() as locks:
        if require_preview:
            _preview(repo_root, state, 'clean', targets, True, save, force=force)
        for item in targets:
            _guard_cleanup(state, item['step_id'], locks, home=home)
            _check_target(repo_root, item)
            if not force:
                _safe_to_remove(repo_root, item, prediction, state)
        for item in targets:
            # Earlier removals and checkpoints can take time. Revalidate before forcing.
            _check_target(repo_root, item)
            flags = ['--force'] if force or _safe_to_remove(repo_root, item, prediction, state) else []
            _git(repo_root, 'worktree', 'remove', *flags, '--', item['path'])
            state.setdefault('cleaned_steps', []).append(item['step_id'])
            if save:
                save()
            _git(repo_root, 'branch', '-D' if force else '-d', '--', item['branch'])
        result['cleaned'] = True
        result['cleaned_steps'] = [item['step_id'] for item in targets]
        return result

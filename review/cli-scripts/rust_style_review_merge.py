"""Merge approved worker changes deterministically by path and content."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile

def git(tree: Path, *args: str) -> bytes:
    result = subprocess.run(['git', '-C', str(tree), *args], capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors='replace').strip())
    return result.stdout


def safe_path(value: str) -> str:
    if (not isinstance(value, str) or not value or '\\' in value or '\n' in value
            or '\r' in value or '\0' in value or PurePosixPath(value).is_absolute()
            or any(part in ('', '.', '..', '.git') for part in value.split('/'))
            or re.match(r'^[A-Za-z]:', value)):
        raise ValueError(f'无效路径：{value!r}')
    return value


def status_paths(tree: Path) -> dict[str, str]:
    result = {}
    raw = git(tree, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--no-renames')
    for record in raw.split(b'\0'):
        if record:
            status, path = record[:2].decode('ascii'), os.fsdecode(record[3:])
            # These trees contain review state or worktree data, not worker edits.
            if not path.startswith(('.codex/', '.worktree/')):
                result[safe_path(path)] = status
    return result


def changed_paths(tree: Path, head: str) -> list[str]:
    if git(tree, 'rev-parse', 'HEAD').decode().strip() != git(tree, 'rev-parse', head).decode().strip():
        raise ValueError('worker HEAD 偏离固定基线')
    if git(tree, 'diff', '--cached', '--binary', head):
        raise ValueError('worker 存在未经允许的暂存变更')
    return sorted(status_paths(tree))


def patch_for(tree: Path, head: str, path: str) -> bytes:
    path = safe_path(path)
    tracked = bool(git(tree, 'ls-tree', '-r', '--name-only', head, '--', path).strip())
    if tracked:
        return git(tree, 'diff', '--binary', '--no-ext-diff', '--no-renames', head, '--', path)
    outcome = subprocess.run(['git', '-C', str(tree), 'diff', '--binary', '--no-ext-diff',
                              '--no-index', '--', '/dev/null', path], capture_output=True)
    if outcome.returncode not in (0, 1):
        raise RuntimeError(outcome.stderr.decode(errors='replace'))
    return outcome.stdout


def regular_destination(tree: Path, path: str) -> bool:
    destination = tree / safe_path(path)
    return (not destination.is_symlink() and not destination.is_dir()
            and all(not parent.is_symlink() and (not parent.exists() or parent.is_dir())
                    for parent in destination.parents if parent != tree and tree in parent.parents))


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _base_version(tree: Path, head: str, path: str) -> dict:
    entries = git(tree, 'ls-tree', '-z', head, '--', path).split(b'\0')
    entry = next((item for item in entries if item), None)
    if entry is None:
        return {'exists': False, 'mode': None, 'data': None}
    metadata, found_path = entry.split(b'\t', 1)
    mode, kind, oid = metadata.decode().split()
    if os.fsdecode(found_path) != path or kind != 'blob' or mode not in ('100644', '100755'):
        raise ValueError(f'基线不是普通文件：{path}')
    return {'exists': True, 'mode': mode, 'data': git(tree, 'cat-file', 'blob', oid)}


def _worktree_version(tree: Path, path: str) -> dict:
    target = tree / safe_path(path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return {'exists': False, 'mode': None, 'data': None}
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'拒绝合并非普通文件：{path}')
    return {'exists': True, 'mode': '100755' if info.st_mode & 0o111 else '100644',
            'data': target.read_bytes()}


def _same(left: dict, right: dict) -> bool:
    return (left['exists'] == right['exists'] and left['mode'] == right['mode']
            and left['data'] == right['data'])


class TextMergeConflict(ValueError):
    """A normal merge conflict, retaining Git's partially merged candidate."""

    def __init__(self, path: str, merged: bytes, count: int):
        super().__init__(f'三方文本合并冲突：{path}（{count} 个冲突块）')
        self.merged = merged


def _merge_text(runtime: Path, path: str, ours: bytes, base: bytes, theirs: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix='merge-file.', dir=runtime) as temporary:
        directory = Path(temporary)
        ours_path, base_path, theirs_path = (directory / name for name in ('ours', 'base', 'theirs'))
        ours_path.write_bytes(ours)
        base_path.write_bytes(base)
        theirs_path.write_bytes(theirs)
        result = subprocess.run(['git', 'merge-file', '-p', '--diff3',
                                 '-L', 'integration', '-L', 'base', '-L', 'worker',
                                 str(ours_path), str(base_path), str(theirs_path)],
                                capture_output=True)
        if result.returncode == 0:
            return result.stdout
        # merge-file returns the number of conflicts (capped at 127), not
        # simply 1 for every conflicted file. Errors are negative or >127.
        if 1 <= result.returncode <= 127:
            raise TextMergeConflict(path, result.stdout, result.returncode)
        raise RuntimeError(result.stderr.decode(errors='replace').strip()
                           or f'git merge-file 失败：{path}；退出码 {result.returncode}')


def _plan_path(integration: Path, worker: Path, head: str, path: str, runtime: Path,
               *, base_tree: Path | None = None) -> tuple[dict, str]:
    # Dependency snapshots use their original visible files as the merge base,
    # preserving staged/unstaged inputs without creating synthetic Git commits.
    base = _worktree_version(base_tree, path) if base_tree is not None else _base_version(worker, head, path)
    ours = _worktree_version(integration, path)
    theirs = _worktree_version(worker, path)
    if _same(ours, theirs):
        return theirs, 'identical'
    if _same(ours, base):
        return theirs, 'applied'
    if _same(theirs, base):
        return ours, 'unchanged'
    if not (base['exists'] and ours['exists'] and theirs['exists']):
        raise ValueError(f'新增或删除与对侧修改冲突：{path}')
    if b'\0' in base['data'] or b'\0' in ours['data'] or b'\0' in theirs['data']:
        raise ValueError(f'二进制文件冲突：{path}')
    if ours['mode'] != base['mode'] and theirs['mode'] != base['mode'] and ours['mode'] != theirs['mode']:
        raise ValueError(f'文件模式冲突：{path}')
    mode = theirs['mode'] if ours['mode'] == base['mode'] else ours['mode']
    merged = {'exists': True, 'mode': mode,
              'data': _merge_text(runtime, path, ours['data'], base['data'], theirs['data'])}
    return merged, 'auto_merged'


def _archive_conflict(directory: Path, path: str, integration: Path, worker: Path,
                      head: str, reason: str) -> None:
    artifact = directory / 'conflicts' / hashlib.sha256(path.encode()).hexdigest()
    artifact.mkdir(parents=True, exist_ok=True)
    versions = {'base': _base_version(worker, head, path),
                'integration': _worktree_version(integration, path),
                'worker': _worktree_version(worker, path)}
    metadata = {'path': path, 'reason': reason, 'versions': {}}
    for side, version in versions.items():
        metadata['versions'][side] = {'exists': version['exists'], 'mode': version['mode']}
        if version['exists']:
            (artifact / f'{side}.bin').write_bytes(version['data'])
    write_json(artifact / 'metadata.json', metadata)


def _apply_plan(tree: Path, plan: list[tuple[str, dict, str]]) -> None:
    backups = {path: _worktree_version(tree, path) for path, _, _ in plan}
    applied = []
    try:
        for path, version, _ in plan:
            destination = tree / safe_path(path)
            if version['exists']:
                destination.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix='.rust-review-merge-', dir=destination.parent)
                try:
                    with os.fdopen(fd, 'wb') as output:
                        output.write(version['data'])
                    os.chmod(temporary, 0o755 if version['mode'] == '100755' else 0o644)
                    os.replace(temporary, destination)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            elif destination.exists():
                destination.unlink()
            applied.append(path)
    except OSError:
        for path in reversed(applied):
            destination = tree / path
            backup = backups[path]
            if backup['exists']:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(backup['data'])
                os.chmod(destination, 0o755 if backup['mode'] == '100755' else 0o644)
            elif destination.exists():
                destination.unlink()
        raise


def integrate_workers(integration_tree: Path, worker_trees: list[Path], head: str, runtime: Path,
                      approved_paths_by_worker: list[set[str]], *,
                      model: str | None = None, env: dict | None = None,
                      deferred_paths: set[str] = frozenset()) -> list[dict]:
    del model, env
    if len(worker_trees) != len(approved_paths_by_worker):
        raise ValueError('worker 与核准路径集合数量不匹配')
    deferred_paths = {safe_path(path) for path in deferred_paths}
    if not deferred_paths.issubset(set().union(*approved_paths_by_worker)):
        raise ValueError('暂缓路径不属于 worker 核准改动')
    if (git(integration_tree, 'rev-parse', 'HEAD').decode().strip() != head
            or status_paths(integration_tree)
            or git(integration_tree, 'diff', '--cached', '--binary', head)):
        raise ValueError('集成 worktree 不是干净的固定 HEAD')
    runtime.mkdir(parents=True, exist_ok=True)
    results = []
    for number, (worker, approved) in enumerate(zip(worker_trees, approved_paths_by_worker), 1):
        directory = runtime / 'merge' / f'worker-{number}'
        directory.mkdir(parents=True, exist_ok=False)
        approved = {safe_path(path) for path in approved}
        result = {'worker': str(worker), 'applied_paths': [], 'identical_paths': [],
                  'auto_merged_paths': [], 'deferred_paths': [], 'conflict_paths': [], 'unresolved': [],
                  'artifacts': str(directory)}
        try:
            actual = set(changed_paths(worker, head))
            if actual != approved:
                raise ValueError(f'worker 改动与核准路径不符：真实 {sorted(actual)}；核准 {sorted(approved)}')
            plan = []
            for path in sorted(actual):
                if path.startswith('.codex/') or not regular_destination(worker, path) or not regular_destination(integration_tree, path):
                    raise ValueError(f'不允许安全合入此路径：{path}')
                if path in deferred_paths:
                    result['deferred_paths'].append(path)
                    continue
                try:
                    version, decision = _plan_path(integration_tree, worker, head, path, directory)
                except (OSError, RuntimeError, ValueError) as error:
                    result['conflict_paths'].append(path)
                    result['unresolved'].append({'path': path, 'reason': str(error)})
                    try:
                        _archive_conflict(directory, path, integration_tree, worker, head, str(error))
                    except (OSError, RuntimeError, ValueError) as archive_error:
                        result['unresolved'][-1]['reason'] += f'；冲突证据保存失败：{archive_error}'
                    continue
                plan.append((path, version, decision))
            if not result['unresolved']:
                _apply_plan(integration_tree, plan)
                for path, _, decision in plan:
                    if decision == 'identical':
                        result['identical_paths'].append(path)
                    elif decision == 'auto_merged':
                        result['auto_merged_paths'].append(path)
                        result['applied_paths'].append(path)
                    elif decision == 'applied':
                        result['applied_paths'].append(path)
            write_json(directory / 'result.json', result)
        except (OSError, RuntimeError, ValueError) as error:
            result['unresolved'].append({'path': '.', 'reason': str(error)})
            write_json(directory / 'result.json', result)
        results.append(result)
        write_json(runtime / 'merge-results.json', results)
        if result['unresolved']:
            break
    return results

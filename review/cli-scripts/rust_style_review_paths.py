"""Resolve only byte-identical, unambiguous moves without changing project files."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tomllib

from rust_style_review_merge import safe_path, regular_destination
from rust_style_review_state import exact_moves


def tree_changes(tree, *, base_tree=None):
    """Compare Git's pinned HEAD to current owned files, including untracked targets."""
    import rust_style_review_state as state
    current = state.capture_state(tree)
    baseline = (state.capture_state(base_tree) if base_tree is not None
                else dict(current, paths={}))
    # Dependency snapshots are read-only evidence, never project move targets.
    for snapshot in (baseline, current):
        snapshot['paths'] = {p: record for p, record in snapshot['paths'].items()
                             if not p.startswith('.codex/')}
    # diff_states loads absent baseline records from the pinned HEAD.
    return state.diff_states(baseline, current)


def tree_moves(tree):
    return exact_moves(tree_changes(tree))


def _scope(tree, path):
    target = tree / path
    owner = next((p for p in target.parents if (p == tree or tree in p.parents) and (p / 'Cargo.toml').is_file()), tree)
    parts = target.relative_to(owner).parts
    role = next((p for p in parts if p in ('src', 'tests', 'benches', 'examples', 'fuzz')), '')
    return owner, role


def resolve_task(tree, path, *, base_tree=None):
    path = safe_path(path)
    if (tree / path).exists():
        if not regular_destination(tree, path) or not (tree / path).is_file():
            raise ValueError(f'任务路径不是普通文件：{path}')
        return path
    changes = tree_changes(tree, base_tree=base_tree)
    target = exact_moves(changes).get(path)
    if target:
        if _scope(tree, path) != _scope(tree, target):
            raise ValueError(f'移动改变 crate 或源码角色，不能自动解析：{path} → {target}')
        return target
    candidates = sorted(p for p, c in changes.items()
                        if c['before']['kind'] == 'absent' and c['after']['kind'] == 'file'
                        and Path(p).suffix == Path(path).suffix
                        and not p.startswith(('.codex/', '.infra/'))
                        and _scope(tree, p) == _scope(tree, path))
    if candidates:
        raise ValueError(f'缺失任务没有唯一纯移动目标：{path}；候选：{candidates}')
    return None


def exception_overlay(tree):
    """Return original/effective bytes and aliases; never guess or edit an allowlist."""
    relative = '.infra/style/exceptions.toml'
    config = tree / relative
    if not config.exists():
        return None
    if not regular_destination(tree, relative) or not config.is_file():
        raise ValueError(f'例外配置不是普通文件：{relative}')
    original = config.read_bytes()
    document = tomllib.loads(original.decode())
    aliases = {}
    moves = None
    for item in document.get('exceptions', []):
        path = safe_path(item['path'])
        if (tree / path).is_file() and regular_destination(tree, path):
            continue
        if moves is None:
            moves = tree_moves(tree)
        if path not in moves:
            candidates = sorted(p for p, c in tree_changes(tree).items()
                                if c['before']['kind'] == 'absent' and c['after']['kind'] == 'file'
                                and Path(p).suffix == Path(path).suffix)
            raise ValueError(f'例外路径失效且没有唯一纯移动目标：{relative}：{path}；'
                             f'候选：{candidates}；请检查删除、内容变化或多个同内容候选，修正配置后 resume')
        if _scope(tree, path) != _scope(tree, moves[path]):
            raise ValueError(f'例外目标跨 crate 或源码角色：{path} → {moves[path]}')
        aliases[path] = moves[path]
    if not aliases:
        return None
    # Preserve comments, reasons, unknown fields and whitespace. Unsupported TOML
    # spellings fail closed rather than being reformatted or guessed.
    text = original.decode()
    for old, new in aliases.items():
        pattern = re.compile(r'(?m)^(\s*path\s*=\s*)([\"\'])' + re.escape(old) + r'\2(?=\s*(?:#.*)?$)')
        text, count = pattern.subn(lambda m: m[1] + json.dumps(new, ensure_ascii=False), text)
        if count == 0:
            raise ValueError(f'例外路径语法不能安全映射：{old}')
    effective = text.encode()
    return {'path': relative, 'original': original, 'effective': effective,
            'aliases': aliases, 'effective_digest': hashlib.sha256(effective).hexdigest()}


def exception_path_companion(changes, tree, baseline=None):
    """Allow an existing exception policy to follow verified Rust moves only."""
    import copy
    from rust_style_review_merge import git
    relative = '.infra/style/exceptions.toml'
    if not isinstance(changes, dict) or relative not in changes or tree is None:
        return False
    change = changes[relative]
    before, after = change.get('before', {}), change.get('after', {})
    if (before.get('kind') != 'file' or after.get('kind') != 'file'
            or before.get('mode') != after.get('mode')
            or not regular_destination(tree, relative)):
        return False
    try:
        old = baseline if baseline is not None else git(tree, 'show', 'HEAD:' + relative)
        current = (tree / relative).read_bytes()
        if (hashlib.sha256(old).hexdigest() != before.get('digest')
                or hashlib.sha256(current).hexdigest() != after.get('digest')):
            return False
        original = tomllib.loads(old.decode())
        expected = copy.deepcopy(original)
        moves = exact_moves(changes)
        updates = {}
        for entry in expected.get('exceptions', []):
            source = entry.get('path')
            target = moves.get(source)
            if target is None:
                continue
            if (not source.endswith('.rs') or not target.endswith('.rs')
                    or _scope(tree, source) != _scope(tree, target)
                    or (tree / source).exists() or not regular_destination(tree, target)
                    or hashlib.sha256((tree / target).read_bytes()).hexdigest()
                       != changes[target]['after']['digest']):
                return False
            entry['path'] = target
            updates[source] = target
        if not updates or tomllib.loads(current.decode()) != expected:
            return False
        text = old.decode()
        for source, target in updates.items():
            pattern = re.compile(r'(?m)^(\s*path\s*=\s*)([\"\'])' + re.escape(source) + r'\2(?=\s*(?:#.*)?$)')
            text, count = pattern.subn(lambda m: m[1] + json.dumps(target, ensure_ascii=False), text)
            if not count:
                return False
        return current == text.encode()
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        return False

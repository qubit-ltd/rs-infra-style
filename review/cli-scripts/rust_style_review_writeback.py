"""Three-way integration with isolated conflict resolution and guarded writeback.

The live index is never used as a merge index. Retained artifacts contain the
snapshot tree, original versions, agent output and the per-path result.
"""
from __future__ import annotations

import hashlib
from difflib import SequenceMatcher, diff_bytes, unified_diff
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile
import tomllib

from rust_style_review_merge import (
    TextMergeConflict, _base_version, _plan_path, _same, _worktree_version, git,
    regular_destination, safe_path, write_json,
)
from rust_style_review_state import _mask_comments_and_literals

SCHEMA = Path(__file__).parent / 'config/rust-style/merge-result.schema.json'


def _snapshot(tree, selected=None):
    """Capture every worktree file, including ignored files, without following links."""
    result = {}
    if selected is not None:
        for path in selected:
            target = tree / safe_path(path)
            # A directory symlink must never expose its descendants to a copy.
            if any(parent.is_symlink() for parent in target.parents if parent != tree and tree in parent.parents):
                continue
            try:
                info = target.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode):
                result[path] = ('link', None, os.readlink(target))
            elif stat.S_ISREG(info.st_mode):
                result[path] = ('file', stat.S_IMODE(info.st_mode), target.read_bytes())
        return result
    for directory, dirs, files in os.walk(tree, followlinks=False):
        root = Path(directory)
        if root == tree:
            dirs[:] = [name for name in dirs if name != '.git']
            files = [name for name in files if name != '.git']
        for name in list(dirs):
            if (root / name).is_symlink():
                files.append(name)
                dirs.remove(name)
        for name in files:
            target = root / name
            path = target.relative_to(tree).as_posix()
            info = target.lstat()
            if stat.S_ISLNK(info.st_mode):
                result[path] = ('link', None, os.readlink(target))
            elif stat.S_ISREG(info.st_mode):
                result[path] = ('file', stat.S_IMODE(info.st_mode), target.read_bytes())
            else:
                result[path] = ('special', info.st_mode, None)
    return result


def _populate(tree, snapshot):
    for path, (kind, mode, data) in snapshot.items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if kind == 'file':
            target.write_bytes(data)
            target.chmod(mode)
        elif kind == 'link':
            target.symlink_to(data)


def _token(tree, path):
    if not regular_destination(tree, path):
        raise ValueError(f'拒绝非普通文件或符号链接路径：{path}')
    target = tree / path
    try:
        before = target.lstat()
    except FileNotFoundError:
        return None
    data = target.read_bytes()
    after = target.lstat()
    fields = lambda info: (info.st_dev, info.st_ino, info.st_mode,
                           info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if fields(before) != fields(after):
        raise ValueError(f'读取期间文件发生变化：{path}')
    return fields(after), hashlib.sha256(data).hexdigest()


def _archive(directory, path, versions, reason, *, merged=None):
    artifact = directory / 'conflicts' / hashlib.sha256(path.encode()).hexdigest()
    artifact.mkdir(parents=True, exist_ok=True)
    metadata = {'path': path, 'reason': reason, 'versions': {}}
    for side, version in versions.items():
        metadata['versions'][side] = {key: version[key] for key in ('exists', 'mode')}
        if version['exists']:
            (artifact / f'{side}.bin').write_bytes(version['data'])
    if merged is not None:
        (artifact / 'merged.bin').write_bytes(merged)
    base = versions['base']['data'] or b''
    for side in ('ours', 'theirs'):
        data = versions[side]['data'] or b''
        if b'\0' not in base and b'\0' not in data:
            (artifact / f'{side}.diff').write_bytes(b''.join(diff_bytes(
                unified_diff, base.splitlines(keepends=True), data.splitlines(keepends=True),
                fromfile=b'base', tofile=side.encode())))
    write_json(artifact / 'metadata.json', metadata)


def _git_identity(tree):
    """Protect staged entries/flags and HEAD, ignoring harmless stat-cache rewrites."""
    def contents(name):
        target = Path(os.fsdecode(git(tree, 'rev-parse', '--git-path', name)).strip())
        if not target.is_absolute():
            target = tree / target
        return target.read_bytes() if target.exists() else None
    return (git(tree, 'rev-parse', 'HEAD'), contents('HEAD'),
            git(tree, 'ls-files', '--stage', '-v', '-z'),
            git(tree, 'diff', '--cached', '--raw', '--no-abbrev'))


def _validation_snapshot(tree):
    directories = {}
    for directory, children, _ in os.walk(tree, followlinks=False):
        root = Path(directory)
        if root == tree:
            children[:] = [name for name in children if name != '.git']
        directories[root.relative_to(tree).as_posix()] = stat.S_IMODE(root.lstat().st_mode)
    return _snapshot(tree), directories


def _write_guarded(tree, path, version, expected):
    """Check the captured identity again immediately before atomic replacement.

    Directory descriptors prevent parent symlinks from redirecting writes.
    External writers do not honor our locks, so filesystem-wide CAS is not
    available; identity/content checks detect changes during the merge session.
    """
    descriptors = [os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)]
    temporary = None
    try:
        parts = path.split('/')
        for part in parts[:-1]:
            try:
                os.mkdir(part, dir_fd=descriptors[-1])
            except FileExistsError:
                pass
            descriptors.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                       dir_fd=descriptors[-1]))
        parent = descriptors[-1]
        if version['exists']:
            temporary = '.rust-review-' + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
            with os.fdopen(fd, 'wb') as output:
                output.write(version['data'])
                os.fchmod(output.fileno(), 0o755 if version['mode'] == '100755' else 0o644)
        if _token(tree, path) != expected:
            raise ValueError(f'合并期间原工作树发生变化：{path}')
        parent_info = os.fstat(parent)
        current_parent = (tree / path).parent.stat()
        if (parent_info.st_dev, parent_info.st_ino) != (current_parent.st_dev, current_parent.st_ino):
            raise ValueError(f'合并期间父目录发生变化：{path}')
        if version['exists']:
            os.replace(temporary, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
            temporary = None
        elif expected is not None:
            os.unlink(parts[-1], dir_fd=parent)
    finally:
        if temporary is not None:
            os.unlink(temporary, dir_fd=descriptors[-1])
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _module_companions(tree, paths, approved):
    """Limit extra scope to approved counterparts and enclosing module entries."""
    approved = {safe_path(path) for path in approved}
    found = set()
    pending = list(paths)
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        item = Path(path)
        if item.suffix != '.rs':
            continue
        module = item.parent if item.name == 'mod.rs' else item.with_suffix('')
        pair = [module.with_suffix('.rs').as_posix(), (module / 'mod.rs').as_posix()]
        if not all(regular_destination(tree, entry) and (tree / entry).is_file() for entry in pair):
            continue
        candidates = pair + [(module.parent / name).as_posix() for name in ('mod.rs', 'lib.rs', 'main.rs')]
        if module.parent.name:
            candidates.append(module.parent.with_suffix('.rs').as_posix())
        found.update(entry for entry in candidates if entry in approved
                     and regular_destination(tree, entry) and (tree / entry).is_file())
        # Follow only children declared by this colliding module, not arbitrary
        # siblings declared by its enclosing lib.rs/mod.rs.
        for entry in pair:
            if entry not in approved and entry not in paths:
                continue
            contents = _mask_comments_and_literals((tree / entry).read_text())
            for name in re.findall(r'(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z_0-9]*)\s*;', contents):
                pending.append((module / (name + '.rs')).as_posix())
    return found - set(paths)


def _migration_companions(tree, source, base_head, paths, approved, *, base_tree=None):
    """Follow migrated children to their approved entries and registrations.

    Git cannot detect untracked rename targets. Compare meaningful leaf-file
    content, then follow module declarations instead of comparing generic
    mod.rs/main.rs names or shared copyright headers.
    """
    approved = {safe_path(path) for path in approved}
    originals = set(paths)
    found, entries, seen = set(), set(), set()
    visible = {}

    def versions(path):
        if path not in visible:
            visible[path] = [version for side in (tree, source)
                             if regular_destination(side, path)
                             and (version := _worktree_version(side, path))['exists']]
        return visible[path]

    def children(path, data):
        item = Path(path)
        root = item.parent if item.name in ('mod.rs', 'main.rs', 'lib.rs') else item.with_suffix('')
        contents = _mask_comments_and_literals(data.decode(errors='replace'))
        names = re.findall(r'(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z_0-9]*)\s*;', contents)
        return {(root / (name + '.rs')).as_posix() for name in names}

    def include(path):
        if path in approved and versions(path):
            found.add(path)
            entries.add(path)

    def owners(path):
        parent = Path(path).parent
        candidates = [parent / 'mod.rs', parent / 'main.rs']
        if parent.name:
            candidates.append(parent.with_suffix('.rs'))
        for entry in candidates:
            include(entry.as_posix())

    def meaningful(data):
        return [line.strip() for line in _mask_comments_and_literals(
            data.decode(errors='replace')).splitlines() if line.strip()]

    def base_version(path):
        return (_worktree_version(base_tree, path) if base_tree is not None
                else _base_version(source, base_head, path))

    def test_target_move(path):
        # A stable explicit Cargo target name can identify a move even when
        # formatting and renamed functions obscure source similarity.
        for root in Path(path).parents:
            manifest = (root / 'Cargo.toml').as_posix()
            if not regular_destination(source, manifest):
                return None
            current = _worktree_version(source, manifest)
            if current['exists']:
                break
        else:
            return None
        try:
            if base_tree is not None and not regular_destination(base_tree, manifest):
                return None
            previous = base_version(manifest)
            if not previous['exists']:
                return None
            old_tests = tomllib.loads(previous['data'].decode()).get('test', [])
            new_tests = tomllib.loads(current['data'].decode()).get('test', [])
            if not all(isinstance(items, list) and all(isinstance(item, dict) for item in items)
                       for items in (old_tests, new_tests)):
                return None
            relative = Path(path).relative_to(root).as_posix()
            old = [item for item in old_tests if item.get('path') == relative]
            if len(old) != 1 or not isinstance(name := old[0].get('name'), str) or not name:
                return None
            if sum(item.get('name') == name for item in old_tests) != 1:
                return None
            new = [item for item in new_tests if item.get('name') == name]
            if len(new) != 1:
                return None
            target = (root / safe_path(new[0].get('path'))).as_posix()
            if (target in approved - originals and Path(target).suffix == '.rs'
                    and regular_destination(source, target)
                    and _worktree_version(source, target)['exists']
                    and not base_version(target)['exists']):
                return target
        except (OSError, ValueError, RuntimeError):
            return None
        return None

    def source_code(data):
        return _mask_comments_and_literals(data.decode(errors='replace'))

    def declarations(code):
        return set(re.findall(r'\b(?:struct|enum|union|trait|type)\s+(?:r#)?([A-Za-z_]\w*)', code))

    def extracted_type_owners(path, base):
        # Both sides can retain a module entry after a type and its impls
        # move into a nested owner file. Check each side's own source pair.
        item = Path(path)
        root = item.parent if item.name in ('mod.rs', 'main.rs', 'lib.rs') else item.with_suffix('')
        original = declarations(source_code(base['data']))
        for side in (tree, source):
            code = source_code(_worktree_version(side, path)['data'])
            removed = original - declarations(code)
            if not removed:
                continue
            modules = set(re.findall(r'\bmod\s+(?:r#)?([A-Za-z_]\w*)\s*;', code))
            for candidate in approved - originals:
                target = Path(candidate)
                module = target.parent.name if target.name == 'mod.rs' else target.stem
                if (target.suffix != '.rs' or root not in target.parents or module not in modules
                        or not regular_destination(side, candidate)):
                    continue
                version = _worktree_version(side, candidate)
                if version['exists'] and removed & declarations(source_code(version['data'])):
                    include(candidate)
                    owners(candidate)

    pending = list(paths)
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        if Path(path).suffix != '.rs':
            continue
        base = base_version(path)
        if not base['exists'] or b'\0' in base['data']:
            continue
        if len(versions(path)) == 2:
            extracted_type_owners(path, base)
            continue
        owners(path)
        for child in children(path, base['data']):
            if child in approved:
                include(child)
                pending.append(child)
        if regular_destination(source, path) and not _worktree_version(source, path)['exists']:
            if target := test_target_move(path):
                include(target)
                owners(target)
                continue
        # Generic entry names are related through their children, never through
        # text similarity: unrelated modules often share almost their whole header.
        if Path(path).name in ('mod.rs', 'main.rs', 'lib.rs'):
            continue
        baseline = meaningful(base['data'])
        if not baseline:
            continue
        renamed = set()
        for candidate in approved - originals - {path}:
            item, target = Path(path), Path(candidate)
            same_name = target.name == item.name
            if not same_name and (target.suffix != '.rs' or target.parent != item.parent):
                continue
            for version in versions(candidate):
                if (b'\0' not in version['data'] and SequenceMatcher(
                        None, baseline, meaningful(version['data'])).ratio() >= (0.5 if same_name else 0.8)):
                    if same_name:
                        include(candidate)
                        owners(candidate)
                    elif not base_version(candidate)['exists']:
                        renamed.add(candidate)
                    break
        # A cross-name candidate must be a unique, new, highly similar sibling
        # in the already approved scope. The agent still resolves the move.
        if len(renamed) == 1:
            candidate = renamed.pop()
            include(candidate)
            owners(candidate)
    # Keep whole approved registration groups available, including source-only
    # children and siblings added by another worker (e.g. outbox tests).
    seen.clear()
    while entries:
        entry = entries.pop()
        if entry in seen:
            continue
        seen.add(entry)
        for version in versions(entry):
            for child in children(entry, version['data']):
                include(child)
    return found - originals


def _resolve(tree, directory, conflicts, run_codex, model, env, companions=frozenset(), *, source=None):
    """Retry an untouched, unresolved batch once per conflict, with separate journals."""
    if len(conflicts) < 2 or run_codex is None:
        return _resolve_once(tree, directory, conflicts, run_codex, model, env,
                             companions, source=source)
    before = _snapshot(tree)
    result = _resolve_once(tree, directory, conflicts, run_codex, model, env,
                           companions, source=source)
    resolved, error, findings, reasons = result
    if (len(conflicts) < 2 or run_codex is None or resolved or error
            or _snapshot(tree) != before):
        return result
    # A broad successful invocation can still do no work. Narrow the mandatory
    # task, retaining permission to finish coupled migrations atomically.
    resolved, findings, reasons = {}, [], dict(reasons)
    coupled = False
    for number, path in enumerate(sorted(conflicts), 1):
        if path in resolved:
            continue
        artifacts = directory / f'focused-{number:03d}'
        artifacts.mkdir()
        print(f'  冲突整批未修改文件，逐项处理：{path}；日志：{artifacts}', flush=True)
        extra = (set(companions) | set(conflicts)) - {path} - set(resolved)
        current, error, context, pending = _resolve_once(
            tree, artifacts, {path: conflicts[path]}, run_codex, model, env,
            extra, source=source, evidence_directory=directory)
        if error:
            reasons[path] = error
            break
        coupled = coupled or bool(set(current) - {path})
        resolved.update(current)
        findings.extend(item for item in context if item['path'] not in conflicts)
        reasons.update(pending)
        for completed in current:
            reasons.pop(completed, None)
    unresolved = set(conflicts) - set(resolved)
    if unresolved and coupled:
        # Companion edits must never publish half of a coupled migration.
        return {}, '模块关联修复仍有未解决项，保留整组现场', findings, reasons
    return resolved, None, findings, reasons


def _resolve_once(tree, directory, conflicts, run_codex, model, env, companions=frozenset(), *,
                  source=None, evidence_directory=None):
    if not conflicts or run_codex is None:
        return {}, None, [], {}
    evidence_directory = evidence_directory or directory
    schema = json.loads(SCHEMA.read_text())
    resolution_actions = set(schema['properties']['conflicts']['items']
                            ['properties']['resolution']['enum'])
    output = directory / 'agent-result.json'
    log = directory / 'agent.log'
    command = ['codex', 'exec', '--ephemeral', '-C', str(tree), '--output-schema',
               str(SCHEMA), '--output-last-message', str(output)]
    if model:
        command.extend(['--model', model])
    command.append('-')
    allowed = set(conflicts) | set(companions)
    prompt = (f'在隔离工作树中解决 Rust 风格及必要集成修复的三方冲突。只允许修改 {sorted(allowed)}。'
              f'必须逐项报告的原始冲突：{sorted(conflicts)}。'
              f'只需逐项阅读本次必须报告路径在 {evidence_directory / "conflicts"} 下 base.bin、ours.bin、theirs.bin 和 metadata.json。'
              '先阅读 ours.diff、theirs.diff 定位两侧实际改动；文本冲突另有 merged.bin，'
              '它保留 Git 已自动合并的内容并用 diff3 标记待解决块，可据此逐块完成合并。'
              '工作树中的冲突文件仍为 ours，报告 merge/rename 前须实际写入解决后的内容；'
              '优先保留 ours 中当前 HEAD、暂存及未暂存的功能意图，结合 theirs 风格修正；'
              '不得整文件盲目覆盖。无法确定时标记 unresolved，保留现场。'
              '不得修改其他路径、符号链接、HEAD 或 index，不执行 git add/commit/push 或项目脚本。'
              '按 schema 返回 conflicts：每个路径提供 resolution 和具体 evidence；'
              '测试迁移或重命名用 rename，包含保留旧路径删除的情形；'
              'Cargo 默认自动发现 tests/<target>/main.rs 多文件测试入口，无须显式 [[test]]；'
              '先读取 Cargo.toml 核对 autotests 和显式目标设置，不因缺少 [[test]] 就判定入口失效。'
              '先核对迁移目标、模块入口及两侧改动，保持所有测试场景，目标也须遵守允许修改的路径范围。'
              '无法解决项同时记入 unresolved；范围外发现的问题可以报告，但不得修改，调度器会交给后续检查。删除文件须有明确三方证据。')
    if source is not None:
        prompt += (f'\n完整 theirs 工作树（只读）：{source}。'
                   '可在该目录搜索迁移目标、模块入口、实现和调用点，与当前隔离工作树对照；'
                   '当目标文件出现看似新增的方法或类型时，检查固定 HEAD 中其他源码文件及 theirs 对这些文件的差异，'
                   '确认是否由跨文件迁移而来；例如可通过 `git show HEAD:<原路径>` 核对原定义。'
                   '若证实为迁移，合并目标文件时保留原有 API 和实现，并核对迁移源是否已删除相应定义，避免丢失或重复；'
                   '仅当证据不足以确认行为时才保留 unresolved。'
                   '不要仅因单个文件快照缺少调用端而停止核对。不得修改该目录或从中整树覆盖。')
    if companions:
        prompt += (f'\n额外允许的模块关联入口：{sorted(companions)}；这些路径均来自已核准的 worker 改动。'
                   '仅为解决模块入口冲突、已获准的源码迁移或测试迁移，同步关联目标及模块入口；'
                   '仅阅读本项解决所需的关联路径；其三方版本位于原证据目录的 module-context 或 conflicts 下。先合并两侧全部测试注册、文档和 cfg，'
                   '同一模块保留唯一常规入口；不同 Cargo 测试目标可以各自保留注册，'
                   '不通过 #[path] 绕过冲突或丢弃测试。'
                   '额外入口的实际改动必须在 changed_paths 中逐项报告具体理由；'
                   '返回前将 changed_paths 与本次调用前后的工作树差异逐项核对；'
                   '所有被新增、修改或删除的关联入口都必须列出，包括从 ours 删除状态恢复的旧测试文件；'
                   '无法整体解决时保留 unresolved，不只完成一半迁移。')
    (directory / 'agent-prompt.txt').write_text(prompt, encoding='utf-8')
    before = _snapshot(tree)
    identity = _git_identity(tree)
    try:
        agent_env = dict(os.environ if env is None else env)
        with tempfile.TemporaryDirectory(prefix='rust-review-cargo-target-') as cargo_target:
            agent_env['CARGO_TARGET_DIR'] = cargo_target
            outcome = run_codex(command, log, prompt, agent_env)
        if outcome.returncode:
            raise ValueError(f'冲突 agent 失败：{outcome.returncode}')
        after = _snapshot(tree)
        changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
        if changed - allowed:
            raise ValueError(f'冲突 agent 修改了范围外路径：{sorted(changed - allowed)}')
        if identity != _git_identity(tree):
            raise ValueError('冲突 agent 修改了 HEAD 或 index')
        response = json.loads(output.read_text())
        records = response['conflicts']
        if not isinstance(records, list) or not isinstance(response['unresolved'], list):
            raise ValueError('冲突 agent 协议错误')
        paths = [item['path'] for item in records]
        if (len(paths) != len(set(paths))
                or not set(conflicts).issubset(paths)
                or set(paths) - allowed):
            raise ValueError('冲突 agent 未逐项说明全部冲突，或报告了范围外路径')
        unresolved_reasons = {safe_path(item['path']): item['reason'] for item in response['unresolved']}
        unresolved = set(unresolved_reasons)
        changed_records = response['changed_paths']
        if (not isinstance(changed_records, list)
                or any(item['path'] not in allowed for item in changed_records)):
            raise ValueError('冲突 agent 报告包含范围外路径')
        extra_changes = changed & set(companions)
        reported = {item['path']: item.get('reason') for item in changed_records}
        missing_change_reasons = sorted(
            path for path in extra_changes
            if not isinstance(reported.get(path), str) or not reported[path].strip())
        if missing_change_reasons:
            raise ValueError(f'模块关联入口的实际改动缺少逐项理由：{missing_change_reasons}')
        context_findings = [dict(item, path=safe_path(item['path']))
                            for item in response['unresolved'] if item['path'] not in conflicts]
        resolved = {}
        for item in records:
            path = item['path']
            action = item['resolution']
            if not isinstance(action, str) or action not in resolution_actions:
                raise ValueError(f'冲突 agent 返回未知 resolution：{action!r}；路径：{path}')
            # Actions describe the resolution already materialized in this tree.
            # Accept every schema-declared success action, including rename.
            if (path in unresolved or action == 'unresolved'
                    or not isinstance(item['evidence'], str) or not item['evidence'].strip()):
                continue
            if not regular_destination(tree, path):
                continue
            version = _worktree_version(tree, path)
            if version['exists'] and re.search(rb'^(?:<{7}|={7}|>{7})(?: |$)', version['data'], re.M):
                continue
            resolved[path] = version
        if extra_changes:
            if set(conflicts) - set(resolved) or extra_changes & unresolved:
                raise ValueError('模块关联修复仍有未解决项，保留整组现场')
            for path in sorted(extra_changes):
                if not regular_destination(tree, path):
                    raise ValueError(f'模块关联入口不是安全普通文件：{path}')
                version = _worktree_version(tree, path)
                if version['exists'] and re.search(rb'^(?:<{7}|={7}|>{7})(?: |$)', version['data'], re.M):
                    raise ValueError(f'模块关联入口仍有冲突标记：{path}')
                resolved[path] = version
        return resolved, None, context_findings, unresolved_reasons
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as error:
        return {}, str(error), [], {}


def merge_into_tree(destination, source, base_head, runtime, paths, *, run_codex,
                    model=None, env=None, validate=None, defer_context_findings=False, base_tree=None,
                    related_paths=frozenset()):
    """Merge approved source paths into destination, retaining all conflict evidence.

    ``source`` exposes ``base_head`` as a Git object, or ``base_tree`` supplies
    immutable pre-repair files for dependency snapshots without Git metadata. Destination may have
    advanced HEAD and arbitrary staged, unstaged, or untracked files. Runtime
    must be outside both worktrees. Only named paths can reach destination.
    An optional read-only ``validate(tree, planned_paths)`` callback sees the
    final combined versions and must return a report with ``ok: True``.
    """
    destination, source, runtime = (Path(value).resolve() for value in (destination, source, runtime))
    base_tree = Path(base_tree).resolve() if base_tree is not None else None
    paths = sorted({safe_path(path) for path in paths})
    related_paths = {safe_path(path) for path in related_paths}
    if any(path.startswith('.codex/') for path in related_paths):
        raise ValueError('模块关联范围不得包含审查输入路径')
    if any(path.startswith('.codex/') for path in paths):
        raise ValueError('不得回写审查输入路径')
    if any(runtime == tree or tree in runtime.parents for tree in (destination, source)):
        raise ValueError('合并现场必须位于源与目标工作树之外')
    runtime.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='writeback-', dir=runtime))
    tree = directory / 'tree'
    result = {'applied_paths': [], 'conflict_paths': [], 'artifacts': str(directory),
              'tree': str(tree), 'unresolved': []}
    # Capture original identity before copying the snapshot or invoking an agent.
    tokens = {}
    reasons = {}
    for path in paths:
        try:
            tokens[path] = _token(destination, path)
            if not regular_destination(source, path):
                raise ValueError(f'源路径不是安全普通文件：{path}')
        except (OSError, ValueError) as error:
            reasons[path] = str(error)
    related_tokens = {}
    for path in related_paths - set(paths):
        try:
            related_tokens[path] = _token(destination, path)
        except (OSError, ValueError):
            pass
    visible = {os.fsdecode(path) for path in
               git(destination, 'ls-files', '-z', '--cached', '--others', '--exclude-standard').split(b'\0') if path}
    snapshot = _snapshot(destination, selected=visible | set(paths))
    outcome = subprocess.run(['git', 'clone', '--quiet', '--shared', '--no-checkout',
                              str(destination), str(tree)], capture_output=True)
    if outcome.returncode:
        raise RuntimeError(outcome.stderr.decode(errors='replace'))
    # This writes only the disposable clone's index; the live index is untouched.
    git(tree, 'read-tree', 'HEAD')
    _populate(tree, snapshot)
    plans, conflicts = {}, {}
    for path in paths:
        if path in reasons:
            continue
        try:
            versions = {'base': (_worktree_version(base_tree, path) if base_tree is not None
                                 else _base_version(source, base_head, path)),
                        'ours': _worktree_version(tree, path),
                        'theirs': _worktree_version(source, path)}
            try:
                version, _ = _plan_path(tree, source, base_head, path, directory, base_tree=base_tree)
                plans[path] = version
            except (ValueError, RuntimeError) as error:
                conflicts[path] = str(error)
                _archive(directory, path, versions, str(error),
                         merged=error.merged if isinstance(error, TextMergeConflict) else None)
        except (OSError, ValueError, RuntimeError) as error:
            reasons[path] = str(error)
    # Populate the safe merged paths so the conflict agent sees integrated context.
    for path, version in plans.items():
        _write_guarded(tree, path, version, _token(tree, path))
    companions = _module_companions(tree, conflicts, related_paths)
    companions |= _migration_companions(tree, source, base_head, conflicts,
                                        set(paths) | related_paths, base_tree=base_tree)
    companions = {path for path in companions if path in tokens or path in related_tokens}
    result['module_context_paths'] = sorted(companions)
    for path in sorted(companions):
        versions = {'base': (_worktree_version(base_tree, path) if base_tree is not None
                             else _base_version(source, base_head, path)),
                    'ours': _worktree_version(tree, path), 'theirs': _worktree_version(source, path)}
        _archive(directory / 'module-context', path, versions, '同名模块入口的关联上下文')
    resolved, agent_error, context_findings, unresolved_reasons = _resolve(
        tree, directory, conflicts, run_codex, model, env, companions, source=source)
    result['context_findings'] = context_findings
    plans.update(resolved)
    extra_paths = set(resolved) - set(paths)
    for path in extra_paths:
        if path not in tokens:
            tokens[path] = related_tokens[path]
    paths = sorted(set(paths) | extra_paths)
    for path, reason in conflicts.items():
        if path not in resolved:
            reasons[path] = agent_error or unresolved_reasons.get(path) or reason
    if context_findings and not defer_context_findings:
        for path in plans:
            reasons[path] = '合并后仍有上下文问题，保留原工作树；详见 context_findings'
    if validate is not None and plans:
        # Materialize the exact planned versions again, including agent results,
        # so validation never observes a stale pre-resolution merge candidate.
        for path, version in list(plans.items()):
            try:
                if not _same(_worktree_version(tree, path), version):
                    _write_guarded(tree, path, version, _token(tree, path))
            except (OSError, ValueError, RuntimeError) as error:
                reasons[path] = f'无法准备合并后验收现场：{error}'
                del plans[path]
        planned_paths = tuple(sorted(path for path in plans if path not in reasons))
        if planned_paths:
            try:
                before, identity = _validation_snapshot(tree), _git_identity(tree)
                report = validate(tree, list(planned_paths))
                if not isinstance(report, dict) or type(report.get('ok')) is not bool:
                    raise ValueError('合并后验收必须返回含布尔 ok 的报告')
                result['validation'] = report
                if before != _validation_snapshot(tree) or identity != _git_identity(tree):
                    result['validation'] = {**report, 'ok': False,
                                            'reason': '只读验收修改了隔离工作树或 HEAD/index'}
            except Exception as error:
                result['validation'] = {'ok': False, 'reason': f'合并后验收异常：{error}'}
            if not result['validation']['ok']:
                for path in planned_paths:
                    reasons[path] = '合并后验收失败，保留原工作树；详见 validation 报告'
    module_changes = set(resolved) & companions
    if module_changes:
        group = set(conflicts) | module_changes
        try:
            for path in sorted(group):
                if _token(destination, path) != tokens[path]:
                    raise ValueError(f'模块关联合并期间原工作树发生变化：{path}')
        except (OSError, ValueError) as error:
            for path in group:
                reasons[path] = str(error)
    for path in paths:
        if path in reasons:
            continue
        try:
            # Even identical/no-op outcomes must not mask concurrent source edits.
            if _token(destination, path) != tokens[path]:
                raise ValueError(f'合并期间原工作树发生变化：{path}')
            if not _same(_worktree_version(destination, path), plans[path]):
                _write_guarded(destination, path, plans[path], tokens[path])
                result['applied_paths'].append(path)
        except (OSError, ValueError, RuntimeError) as error:
            reasons[path] = str(error)
    result['conflict_paths'] = sorted(reasons)
    result['unresolved'] = [{'path': path, 'reason': reasons[path]} for path in sorted(reasons)]
    write_json(directory / 'result.json', result)
    return result


def write_back(repo, source, base_head, runtime, paths, *, run_codex, model=None, env=None,
               validate=None, base_tree=None):
    """Apply final style changes without altering the live repository index or HEAD."""
    return merge_into_tree(repo, source, base_head, runtime, paths,
                           run_codex=run_codex, model=model, env=env, validate=validate, base_tree=base_tree)

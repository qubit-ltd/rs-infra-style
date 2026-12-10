"""Snapshot and validate per-file Rust review sessions."""

from __future__ import annotations

from collections import defaultdict
import hashlib
import difflib
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import subprocess
import tomllib
import os


RESULT_KEYS = {'main_file', 'rules', 'inline_tests', 'read_paths', 'changed_paths',
               'unresolved', 'validations'}
CHANGE_TYPES = {'ADDED', 'MODIFIED', 'DELETED', 'MOVED_FROM', 'MOVED_TO'}


def is_paired_diagnostic(path: str, paths) -> bool:
    return path.endswith('.stderr') and str(PurePosixPath(path).with_suffix('.rs')) in paths


def _deferred_diagnostic_lines(path, changes, tree, main_file):
    """Allow line-only repairs for this fixture's earlier uncommitted Rust edit."""
    if (tree is None or not main_file or main_file in changes
            or not main_file.endswith('.rs') or 'tests' not in PurePosixPath(main_file).parts
            or path != str(PurePosixPath(main_file).with_suffix('.stderr'))
            or changes[path].get('change') != 'MODIFIED'):
        return False
    try:
        source = tree / _safe_path(main_file)
        diagnostic = tree / _safe_path(path)
        if source.is_symlink() or diagnostic.is_symlink():
            return False
        content = source.read_text()
        if source.read_bytes() == _git(tree, 'show', f'HEAD:{main_file}'):
            return False
        baseline = _git(tree, 'show', f'HEAD:{path}').decode()
        current = diagnostic.read_text()
        lines = content.splitlines()
        location = re.compile(r'^\s*(?:-->|:::)\s+(.+\.rs):(\d+):(\d+)\s*$')
        snippet = re.compile(r'^\s*(\d+)\s*\| ?(.*)$')
        locations = snippets = 0
        for line in current.splitlines():
            if match := location.match(line):
                if not main_file.endswith(match[1]) or not 0 < int(match[2]) <= len(lines):
                    return False
                locations += 1
            elif match := snippet.match(line):
                number = int(match[1])
                if not 0 < number <= len(lines) or lines[number - 1] != match[2]:
                    return False
                snippets += 1
        def normalize(text):
            result = []
            for line in text.splitlines():
                if match := location.match(line):
                    result.append(f'LOCATION {match[1]}:<line>:{match[3]}')
                elif match := snippet.match(line):
                    result.append('SOURCE ' + match[2])
                else:
                    result.append(line.lstrip())
            return result
        return bool(locations and snippets and normalize(baseline) == normalize(current))
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return False


def validate_style_paths(changes, *, tree=None, main_file=None, repository_scope=False, exception_baseline=None) -> None:
    if repository_scope:
        for path in changes:
            _safe_path(path)
            if path == '.codex' or path.startswith('.codex/'):
                raise ValueError(f'禁止修改审查输入：{path}')
            if tree is not None:
                target = tree / path
                if target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                              if parent != tree and tree in parent.parents):
                    raise ValueError(f'改动路径是符号链接：{path}')
                try:
                    target.resolve(strict=False).relative_to(tree.resolve())
                except ValueError as error:
                    raise ValueError(f'改动路径不属于当前仓库：{path}') from error
                if subprocess.run(['git', '-C', str(tree), 'check-ignore', '-q', '--', path],
                                  capture_output=True).returncode == 0:
                    raise ValueError(f'被忽略的文件不可合入：{path}')
        return
    companion = False
    if '.infra/style/exceptions.toml' in changes and tree is not None:
        from rust_style_review_paths import exception_path_companion
        companion = exception_path_companion(changes, tree, exception_baseline)
    invalid = [path for path in changes
               if not (companion and path == '.infra/style/exceptions.toml')
               and not path.endswith('.rs') and not is_paired_diagnostic(path, changes)
               and not _deferred_diagnostic_lines(path, changes, tree, main_file)]
    if invalid:
        raise ValueError(f'风格任务修改了非 Rust 文件或缺少配套 Rust 改动：{sorted(invalid)}')


TEST_ATTRIBUTE = r'#\s*\[\s*(?:\w+\s*::\s*)*test\s*(?:\([^]]*\)\s*)?\]'
TEST_FUNCTION = re.compile(TEST_ATTRIBUTE + r'\s*(?:#\s*\[[^]]+\]\s*)*'
                           r'(?:(?:pub(?:\s*\([^)]*\))?|async|unsafe)\s+)*'
                           r'fn\s+((?:r#)?\w+)')


def _strip_validation_note(command: str) -> str:
    return re.sub(r'\s*(?:（[^（）]*）|\([^()]*\))\s*$', '', command).strip()


def cargo_check_signatures(command: str) -> set[tuple[str, ...]]:
    try:
        lexer = shlex.shlex(_strip_validation_note(command), posix=True,
                            punctuation_chars=';&')
        lexer.whitespace_split = True
        parts = list(lexer)
    except ValueError:
        return set()
    signatures = set()
    group = []
    for part in [*parts, ';']:
        if part in (';', '&&', '||'):
            for index, token in enumerate(group[:-1]):
                if Path(token).name == 'cargo' and group[index + 1] == 'check':
                    signatures.add(tuple(value for value in group[index:]
                                         if value != '--offline'))
            group = []
        else:
            group.append(part)
    return signatures


def cargo_check_success_covers_failure(success: tuple[str, ...],
                                       failure: tuple[str, ...]) -> bool:
    if success == failure:
        return True
    return ('--locked' in success and '--locked' not in failure
            and tuple(part for part in success if part != '--locked') == failure)


def _git(tree: Path, *args: str) -> bytes:
    result = subprocess.run(['git', '-C', str(tree), *args], capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors='replace').strip())
    return result.stdout


def _safe_path(value: str) -> str:
    if (not isinstance(value, str) or not value or '\\' in value or '\n' in value or '\r' in value
            or PurePosixPath(value).is_absolute()
            or any(part in ('', '.', '..', '.git') for part in value.split('/'))
            or re.match(r'^[A-Za-z]:', value)):
        raise ValueError(f'无效工作树相对路径：{value!r}')
    return value


def _status_paths(tree: Path) -> set[str]:
    raw = _git(tree, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--no-renames')
    return {os.fsdecode(record[3:]) for record in raw.split(b'\0') if record}


def _rust_paths(tree: Path) -> set[str]:
    found = set()
    def fail_walk(error):
        raise error

    for directory, subdirectories, files in os.walk(tree, followlinks=False, onerror=fail_walk):
        subdirectories[:] = [name for name in subdirectories
                             if name not in {'.git', 'target', 'node_modules', 'vendor', 'generated', '.codex'}]
        for name in files:
            if name.endswith('.rs'):
                found.add((Path(directory) / name).relative_to(tree).as_posix())
    return found


def _file_state(path: Path) -> dict:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {'kind': 'absent', 'mode': None, 'digest': None, 'data': None}
    if stat.S_ISLNK(info.st_mode):
        data = os.fsencode(os.readlink(path))
        return {'kind': 'symlink', 'mode': None, 'digest': hashlib.sha256(data).hexdigest()}
    if not stat.S_ISREG(info.st_mode):
        return {'kind': 'special', 'mode': None, 'digest': None}
    digest = hashlib.sha256()
    with path.open('rb') as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return {'kind': 'file', 'mode': '100755' if info.st_mode & 0o111 else '100644',
            'digest': digest.hexdigest()}


def exact_moves(changes):
    """Both ends must be unique, regular files with identical mode and digest."""
    sources, targets = defaultdict(list), defaultdict(list)
    for path, change in changes.items():
        old, new = change.get('before'), change.get('after')
        if not isinstance(old, dict) or not isinstance(new, dict):
            continue
        if old['kind'] == 'file' and new['kind'] == 'absent':
            sources[(old['digest'], old['mode'])].append(path)
        elif old['kind'] == 'absent' and new['kind'] == 'file':
            targets[(new['digest'], new['mode'])].append(path)
    return {paths[0]: targets[key][0] for key, paths in sources.items()
            if len(paths) == 1 and len(targets[key]) == 1
            and Path(paths[0]).suffix == Path(targets[key][0]).suffix}


def capture_state(tree: Path, extra_paths=()) -> dict:
    head = _git(tree, 'rev-parse', 'HEAD').decode().strip()
    staged = hashlib.sha256(_git(tree, 'diff', '--cached', '--binary', 'HEAD')).hexdigest()
    paths = _status_paths(tree) | _rust_paths(tree) | {_safe_path(path) for path in extra_paths}
    records = {}
    for relative in sorted(paths):
        relative = _safe_path(relative)
        target = tree / relative
        if any(parent.is_symlink() for parent in target.parents if parent != tree and tree in parent.parents):
            raise ValueError(f'路径父目录是符号链接：{relative}')
        records[relative] = _file_state(target)
    return {'tree': str(tree), 'head': head, 'staged': staged, 'paths': records}


def diff_states(before: dict, after: dict) -> dict[str, dict]:
    if before['head'] != after['head']:
        raise ValueError('审查会话改变了 HEAD')
    if before['staged'] != after['staged']:
        raise ValueError('审查会话改变了暂存区')
    left, right = before['paths'], after['paths']
    tree = Path(before['tree'])

    def baseline(path: str) -> dict:
        entries = _git(tree, 'ls-tree', '-z', before['head'], '--', path).split(b'\0')
        entry = next((item for item in entries if item), None)
        if entry is None:
            return {'kind': 'absent', 'mode': None, 'digest': None}
        metadata, raw_path = entry.split(b'\t', 1)
        mode, kind, oid = metadata.decode().split()
        if os.fsdecode(raw_path) != path or kind != 'blob' or mode not in ('100644', '100755'):
            raise ValueError(f'基线不是普通文件：{path}')
        data = _git(tree, 'cat-file', 'blob', oid)
        return {'kind': 'file', 'mode': mode, 'digest': hashlib.sha256(data).hexdigest()}

    changes = {}
    for path in left.keys() | right.keys():
        old = left.get(path)
        new = right.get(path)
        if old is None:
            old = baseline(path)
        if new is None:
            new = baseline(path)
        if old['kind'] == new['kind'] and old['mode'] == new['mode'] and old['digest'] == new['digest']:
            continue
        if old['kind'] == 'absent':
            action = 'ADDED'
        elif new['kind'] == 'absent':
            action = 'DELETED'
        else:
            action = 'MODIFIED'
        changes[path] = {'change': action, 'before': old, 'after': new}
    for source, target in exact_moves(changes).items():
        changes[source]['change'] = 'MOVED_FROM'
        changes[target]['change'] = 'MOVED_TO'
    for path, change in changes.items():
        for side in ('before', 'after'):
            if change[side]['kind'] in ('symlink', 'special'):
                raise ValueError(f'审查会话创建或修改了非普通文件：{path}')
    return changes


def apply_reported_move_hints(changes: dict[str, dict], result: dict, tree: Path,
                              head: str, minimum_similarity: float = 0.60) -> None:
    reported = {item['path']: item['change'] for item in result.get('changed_paths', [])
                if isinstance(item, dict) and isinstance(item.get('path'), str)}
    sources = [path for path, change in reported.items() if change == 'MOVED_FROM']
    targets = [path for path, change in reported.items() if change == 'MOVED_TO']
    if len(sources) != len(targets):
        return
    candidates = []
    for source in sources:
        source_change = changes.get(source)
        if not source_change or source_change['change'] != 'DELETED':
            continue
        try:
            old = _git(tree, 'show', f'{head}:{source}')
        except RuntimeError:
            continue
        for target in targets:
            target_change = changes.get(target)
            if not target_change or target_change['change'] != 'ADDED':
                continue
            new_path = tree / _safe_path(target)
            try:
                new = new_path.read_bytes()
            except OSError:
                continue
            similarity = difflib.SequenceMatcher(None, old, new, autojunk=False).ratio()
            if similarity >= minimum_similarity:
                candidates.append((similarity, source, target))
    best_by_source = {}
    best_by_target = {}
    for similarity, source, target in candidates:
        best_by_source.setdefault(source, []).append((similarity, target))
        best_by_target.setdefault(target, []).append((similarity, source))
    for source, choices in best_by_source.items():
        choices.sort(reverse=True)
        similarity, target = choices[0]
        if len(choices) > 1 and choices[1][0] == similarity:
            continue
        target_choices = sorted(best_by_target[target], reverse=True)
        if target_choices[0][1] != source or (len(target_choices) > 1 and target_choices[1][0] == similarity):
            continue
        changes[source]['change'] = 'MOVED_FROM'
        changes[target]['change'] = 'MOVED_TO'


def reconcile_reported_changes(changes: dict[str, dict], result: dict, *,
                               discard_unchanged: bool = False) -> list[dict]:
    """Derive file facts from snapshots; never invent evidence for actual edits.

    Legacy callers remain strict. The task engine may discard validated surplus
    claims about unchanged files, keeping those declarations as audit evidence.
    """
    reported = result.get('changed_paths')
    if not isinstance(reported, list):
        raise ValueError('changed_paths 必须为列表')
    paths = set()
    for item in reported:
        if (not isinstance(item, dict) or set(item) != {'path', 'change', 'reason'}
                or item['change'] not in CHANGE_TYPES or not _evidence(item['reason'])):
            raise ValueError('changed_paths 记录无效')
        path = _safe_path(item['path'])
        if path in paths:
            raise ValueError(f'changed_paths 重复路径：{path}')
        paths.add(path)
    if set(changes) - paths or (paths - set(changes) and not discard_unchanged):
        raise ValueError(f'审查结果改动路径不符：真实 {sorted(changes)}；报告 {sorted(paths)}')
    discarded = [dict(item, disposition='unchanged_since_task_baseline')
                 for item in reported if item['path'] not in changes]
    result['changed_paths'] = [item for item in reported if item['path'] in changes]
    for item in result['changed_paths']:
        item['change'] = changes[item['path']]['change']
    return discarded


def rule_ids(rules_file: Path | None = None) -> set[str]:
    if rules_file is None:
        from rust_style_review_standard import RULES
        rules_file = RULES
    content = rules_file.read_text(encoding='utf-8')
    return set(re.findall(r'^\| ([A-Z]+-\d+) \|', content, re.M))


def _mask_comments_and_literals(content: str, *, keep_literals: bool = False) -> str:
    masked = list(content)

    def hide(start: int, stop: int) -> None:
        for index in range(start, stop):
            if masked[index] != '\n':
                masked[index] = ' '

    index = 0
    while index < len(content):
        if content.startswith('//', index):
            end = content.find('\n', index)
            end = len(content) if end < 0 else end
            if not keep_literals:
                hide(index, end)
            index = end
            continue
        if content.startswith('/*', index):
            start, depth = index, 1
            index += 2
            while index < len(content) and depth:
                if content.startswith('/*', index):
                    depth += 1
                    index += 2
                elif content.startswith('*/', index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            if not keep_literals:
                hide(start, index)
            continue
        raw = re.match(r'(?:br|rb|r)(#*)"', content[index:])
        if raw and (index == 0 or not (content[index - 1].isalnum() or content[index - 1] == '_')):
            closing = '"' + raw.group(1)
            end = content.find(closing, index + len(raw.group()))
            end = len(content) if end < 0 else end + len(closing)
            if not keep_literals:
                hide(index, end)
            index = end
            continue
        if content[index] == '"' or content.startswith('b"', index):
            start = index
            index += 2 if content.startswith('b"', index) else 1
            while index < len(content):
                if content[index] == '\\':
                    index += 2
                elif content[index] == '"':
                    index += 1
                    break
                else:
                    index += 1
            if not keep_literals:
                hide(start, min(index, len(content)))
            continue
        character = re.match(r"'(?:\\.|[^'\\\n])'", content[index:])
        if character:
            if not keep_literals:
                hide(index, index + len(character.group()))
            index += len(character.group())
            continue
        index += 1
    return ''.join(masked)


def inline_test_ids(tree: Path, main_file: str) -> set[str]:
    parts = PurePosixPath(main_file).parts
    try:
        source_index = parts.index('src')
    except ValueError:
        return set()
    if source_index + 1 < len(parts) and parts[source_index + 1] == 'tests':
        return set()
    source = tree / _safe_path(main_file)
    if not source.is_file() or source.is_symlink():
        return set()
    content = _mask_comments_and_literals(source.read_text(encoding='utf-8'))
    return {f'{main_file}:{match.group(1)}:{content.count(chr(10), 0, match.start(1)) + 1}'
            for match in TEST_FUNCTION.finditer(content)}


def _evidence(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_review_result(result: dict, main_file: str, changes: dict,
                           candidates: set[str], expected_rules: set[str], *,
                           check_validation_history: bool = True,
                           allow_findings: bool = False) -> None:
    if not isinstance(result, dict) or set(result) != RESULT_KEYS:
        raise ValueError('审查结果字段不完整或含多余字段')
    if result['main_file'] != main_file:
        raise ValueError(f'审查结果主文件不匹配：{result["main_file"]!r}，预期 {main_file!r}')
    for key in ('rules', 'inline_tests', 'read_paths', 'changed_paths', 'unresolved', 'validations'):
        if not isinstance(result[key], list):
            raise ValueError(f'{key} 必须为列表')
    ids = [item.get('id') for item in result['rules'] if isinstance(item, dict)]
    if (len(ids) != len(result['rules']) or set(ids) != expected_rules
            or len(ids) != len(set(ids))):
        raise ValueError('逐规则 ID 缺失、重复或多余')
    unresolved_ids = set()
    for item in result['unresolved']:
        if (not isinstance(item, dict) or set(item) != {'id', 'path', 'evidence'}
                or not _evidence(item['id']) or not _evidence(item['evidence'])):
            raise ValueError('未解决项记录无效')
        _safe_path(item['path'])
        unresolved_ids.add(item['id'])
    if result['unresolved'] and not allow_findings:
        raise ValueError('单文件审查存在未解决项')
    for item in result['rules']:
        if (set(item) != {'id', 'status', 'evidence'}
                or item['status'] not in ('PASS', 'FAIL', 'FIXED', 'N/A')
                or not _evidence(item['evidence'])):
            raise ValueError('规则结论或证据无效')
        if item['status'] == 'FAIL' and not allow_findings:
            raise ValueError(f'规则审查失败：{item["id"]}')
        if item['id'] == 'VERIFY-001' and item['status'] != 'N/A':
            raise ValueError('VERIFY-001 由调度器执行，单文件会话须标记 N/A')
    if 'VERIFY-001' in unresolved_ids:
        raise ValueError('VERIFY-001 由调度器执行，不属于单文件未解决项')
    if main_file not in result['read_paths']:
        raise ValueError('read_paths 未包含主文件')
    for path in result['read_paths']:
        _safe_path(path)
    found_candidates = []
    for item in result['inline_tests']:
        if (not isinstance(item, dict)
                or set(item) != {'path', 'function', 'line', 'conclusion', 'access_boundary_evidence'}
                or type(item['line']) is not int or item['line'] < 1
                or item['conclusion'] not in ('MOVE_TO_ROOT_TESTS', 'MOVE_TO_SRC_TESTS', 'KEEP_INLINE')
                or not _evidence(item['function']) or not _evidence(item['access_boundary_evidence'])):
            raise ValueError('内嵌测试结论或证据无效')
        _safe_path(item['path'])
        found_candidates.append(f"{item['path']}:{item['function']}:{item['line']}")
    if set(found_candidates) != candidates or len(found_candidates) != len(set(found_candidates)):
        raise ValueError(f'内嵌测试候选覆盖不完整：缺少 {sorted(candidates - set(found_candidates))}；'
                         f'多出 {sorted(set(found_candidates) - candidates)}')
    reported = {}
    for item in result['changed_paths']:
        if (not isinstance(item, dict) or set(item) != {'path', 'change', 'reason'}
                or item['change'] not in CHANGE_TYPES or not _evidence(item['reason'])):
            raise ValueError('changed_paths 记录无效')
        path = _safe_path(item['path'])
        if path in reported:
            raise ValueError(f'changed_paths 重复路径：{path}')
        reported[path] = item['change']
    actual = {path: value['change'] for path, value in changes.items()}
    if reported != actual:
        raise ValueError(f'审查结果改动范围不符：真实 {actual}；报告 {reported}')
    if any(item['status'] == 'FIXED' for item in result['rules']) and not actual:
        raise ValueError('FIXED 结论没有对应的实际改动')
    latest_validations = {}
    for item in result['validations']:
        if (not isinstance(item, dict) or set(item) != {'command', 'exit_code', 'evidence'}
                or not _evidence(item['command']) or type(item['exit_code']) is not int
                or not _evidence(item['evidence'])):
            raise ValueError('验证记录无效')
        if not check_validation_history:
            continue
        command = _strip_validation_note(item['command'])
        try:
            parts = shlex.split(command)
        except ValueError:
            parts = []
        command_groups, current = [], []
        for part in parts:
            if part == '&&':
                if current:
                    command_groups.append(current)
                    current = []
            else:
                current.append(part)
        if current:
            command_groups.append(current)
        if not command_groups:
            command_groups = [parts]
        if len(command_groups) > 1 and item['exit_code'] != 0:
            latest_validations[command] = item
            continue
        for group in command_groups:
            normalized = shlex.join(group)
            if len(group) > 1 and Path(group[0]).name == 'cargo' and group[1] == 'check':
                normalized = shlex.join(part for part in group if part != '--offline')
            if group and Path(group[0]).name == 'rustfmt':
                arguments = group[1:]
                if arguments and arguments[0].startswith('+'):
                    arguments = arguments[1:]
                normalized = 'rustfmt ' + ' '.join(sorted(arguments))
            record = dict(item)
            record['command'] = shlex.join(group)
            if len(command_groups) > 1 and item['exit_code'] == 0:
                record['exit_code'] = 0
            latest_validations[normalized] = record
    def rustfmt_check_signature(item):
        try:
            parts = shlex.split(_strip_validation_note(item['command']))
        except ValueError:
            return None
        groups, current = [], []
        for part in parts:
            if part == '&&':
                if current:
                    groups.append(current)
                    current = []
            else:
                current.append(part)
        if current:
            groups.append(current)
        if not groups:
            return None
        expected_options = None
        paths = set()
        for group in groups:
            if (not group or Path(group[0]).name != 'rustfmt' or '--check' not in group):
                return None
            arguments = group[1:]
            if arguments and arguments[0].startswith('+'):
                arguments = arguments[1:]
            options = tuple(sorted(part for part in arguments if not part.endswith('.rs')))
            if expected_options is not None and options != expected_options:
                return None
            expected_options = options
            paths.update(part for part in arguments if part.endswith('.rs'))
        return expected_options, frozenset(paths)

    validations = list(latest_validations.values())
    successful_cargo_checks = set().union(*(
        cargo_check_signatures(item['command']) for item in result['validations']
        if item['exit_code'] == 0))
    final_rust_paths = {path for path, action in actual.items()
                        if path.endswith('.rs') and action not in ('DELETED', 'MOVED_FROM')}
    for index, item in enumerate(validations):
        if item['exit_code'] != 0:
            if any(cargo_check_success_covers_failure(success, failure)
                   for failure in cargo_check_signatures(item['command'])
                   for success in successful_cargo_checks):
                continue
            try:
                parts = shlex.split(_strip_validation_note(item['command']))
            except ValueError:
                parts = []
            if item['exit_code'] == 1 and parts and Path(parts[0]).name == 'rg':
                continue
            failed_signature = rustfmt_check_signature(item)
            if failed_signature is not None:
                failed_options, failed_paths = failed_signature
                later_paths = set()
                for later in validations[index + 1:]:
                    if later['exit_code'] != 0:
                        continue
                    later_signature = rustfmt_check_signature(later)
                    if later_signature is not None and later_signature[0] == failed_options:
                        later_paths.update(later_signature[1])
                if failed_paths and (
                        failed_paths.issubset(later_paths)
                        or (final_rust_paths and failed_paths & final_rust_paths
                            and final_rust_paths.issubset(later_paths))):
                    continue
            raise ValueError(f'单文件验证失败：{item["command"]} 退出码 {item["exit_code"]}')


def _module_refers_to(source: Path, target: Path) -> bool:
    try:
        text = source.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return False
    code = _mask_comments_and_literals(text, keep_literals=True)
    declaration = re.compile(
        r'#\[\s*path\s*=\s*"([^"\n]+)"\s*\]\s*'
        r'(?:(?:pub(?:\s*\([^)]*\))?)\s+)?mod\s+(?:r#)?[A-Za-z_][A-Za-z_0-9]*\s*;')
    for match in declaration.finditer(code):
        try:
            if (source.parent / match.group(1)).resolve() == target.resolve():
                return True
        except OSError:
            continue
    modules = re.findall(r'\bmod\s+(?:r#)?([A-Za-z_][A-Za-z_0-9]*)\s*;', code)
    module_directory = source.parent
    if source.name not in ('lib.rs', 'main.rs', 'mod.rs'):
        module_directory /= source.stem
    for name in modules:
        candidates = (module_directory / f'{name}.rs', module_directory / name / 'mod.rs')
        if any(candidate.resolve() == target.resolve() for candidate in candidates):
            return True
    return False


def _module_reaches(source: Path, target: Path, visited: set[Path] | None = None) -> bool:
    if source.resolve() == target.resolve():
        return True
    visited = visited or set()
    source = source.resolve()
    if source in visited or not source.is_file() or source.is_symlink():
        return False
    visited.add(source)
    try:
        text = source.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return False
    code = _mask_comments_and_literals(text, keep_literals=True)
    children = []
    path_declaration = re.compile(
        r'#\[\s*path\s*=\s*"([^"\n]+)"\s*\]\s*'
        r'(?:(?:pub(?:\s*\([^)]*\))?)\s+)?mod\s+(?:r#)?[A-Za-z_][A-Za-z_0-9]*\s*;')
    for match in path_declaration.finditer(code):
        children.append(source.parent / match.group(1))
    code = path_declaration.sub(' ', code)
    module_dir = source.parent
    is_cargo_test_root = source.parent.name == 'tests' and source.suffix == '.rs'
    if source.name not in ('lib.rs', 'main.rs', 'mod.rs') and not is_cargo_test_root:
        module_dir /= source.stem
    for name in re.findall(r'\bmod\s+(?:r#)?([A-Za-z_][A-Za-z_0-9]*)\s*;', code):
        children.extend((module_dir / f'{name}.rs', module_dir / name / 'mod.rs'))
    return any(child.resolve() == target.resolve() or _module_reaches(child, target, visited)
               for child in children)


def _references_declared_items(main_file: str, other: str, tree: Path) -> bool:
    try:
        main_text = (tree / main_file).read_text(encoding='utf-8')
        other_text = (tree / other).read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return False
    main_code = _mask_comments_and_literals(main_text)
    other_code = _mask_comments_and_literals(other_text)
    declarations = re.findall(
        r'(?:(?:pub(?:\s*\([^)]*\))?)\s+)?'
        r'(?:trait|struct|enum|type|fn|const|static)\s+(?:r#)?([A-Za-z_][A-Za-z_0-9]*)',
        other_code)
    declarations.extend(re.findall(r'\bmacro_rules!\s*(?:r#)?([A-Za-z_][A-Za-z_0-9]*)', other_code))
    return any(re.search(rf'\b(?:r#)?{re.escape(name)}\b', main_code)
               for name in declarations)


def _related(main_file: str, other: str, tree: Path) -> bool:
    main_path, other_path = Path(main_file), Path(other)
    if _module_refers_to(tree / main_path, tree / other_path) or _module_refers_to(tree / other_path, tree / main_path):
        return True
    if (_references_declared_items(main_file, other, tree)
            or _references_declared_items(other, main_file, tree)):
        return True
    main_dir = main_path.parent / main_path.stem
    other_dir = other_path.parent / other_path.stem
    if main_path.name in ('lib.rs', 'main.rs', 'mod.rs'):
        main_dir = main_path.parent
    if other_path.name in ('lib.rs', 'main.rs', 'mod.rs'):
        other_dir = other_path.parent
    main_has_directory_module = main_path.name not in ('lib.rs', 'main.rs')
    other_has_directory_module = other_path.name not in ('lib.rs', 'main.rs')
    if ((main_has_directory_module and other_path.parent == main_dir)
            or (other_has_directory_module and main_path.parent == other_dir)):
        return True
    if main_file.startswith('src/') and other_path.parent in (Path('tests'), Path('src/tests')):
        module_name = main_path.parent.name if main_path.name == 'mod.rs' else main_path.stem
        test_name = other_path.stem
        if (module_name and test_name.startswith(f'{module_name}_')
                and test_name.endswith('_tests')):
            return True
    if main_file.startswith('src/') and other.startswith('tests/'):
        module_name = main_path.parent.name if main_path.name == 'mod.rs' else main_path.stem
        if module_name:
            for candidate in (tree / 'tests').rglob(f'{module_name}*_tests.rs'):
                candidate_path = candidate.relative_to(tree).as_posix()
                if _module_reaches(tree / other_path, tree / candidate_path):
                    return True
    if (main_file.startswith(('tests/', 'src/tests/'))
            and (other.startswith(('tests/', 'src/tests/'))
                 or other in ('tests.rs', 'src/tests.rs'))):
        return _module_reaches(tree / other_path, tree / main_path)
    return False


def _is_integration_test_registration(path: str, main_file: str, result: dict,
                                     tree: Path, crate_root: Path) -> bool:
    manifest = crate_root / 'Cargo.toml'
    try:
        relative_manifest = manifest.relative_to(tree).as_posix()
    except ValueError:
        return False
    if path != relative_manifest or not (main_file.startswith('tests/') or main_file.startswith('src/tests/')):
        return False
    target = crate_root / 'tests/mod.rs'
    if not target.is_file() or relative_manifest not in result['read_paths'] or 'tests/mod.rs' not in result['read_paths']:
        return False
    validations = {item['command'] for item in result['validations'] if item['exit_code'] == 0}
    if 'cargo metadata --no-deps --format-version 1' not in validations:
        return False
    diff = subprocess.run(['git', '-C', str(tree), 'diff', '--unified=0', '--', relative_manifest],
                          capture_output=True)
    if diff.returncode:
        return False
    additions, deletions = [], []
    for line in diff.stdout.decode(errors='replace').splitlines():
        if line.startswith('+++') or line.startswith('---'):
            continue
        if line.startswith('+') and line[1:].strip():
            additions.append(line[1:].strip())
        elif line.startswith('-') and line[1:].strip():
            deletions.append(line[1:].strip())
    return (not deletions and additions == ['[[test]]', 'name = "integration_tests"',
                                            'path = "tests/mod.rs"'])


def _direct_dependency_source(target: Path, tree: Path, crate_root: Path) -> bool:
    """Permit Rust sources of an explicitly declared local dependency in this repo."""
    try:
        document = tomllib.loads((crate_root / 'Cargo.toml').read_text(encoding='utf-8'))
        sections = [document, *document.get('target', {}).values()]
        for section in sections:
            for name in ('dependencies', 'dev-dependencies', 'build-dependencies'):
                for dependency in section.get(name, {}).values():
                    if not isinstance(dependency, dict) or not isinstance(dependency.get('path'), str):
                        continue
                    root = (crate_root / dependency['path']).resolve()
                    if not root.is_relative_to(tree.resolve()) or not (root / 'Cargo.toml').is_file():
                        continue
                    if target.suffix != '.rs' or not target.resolve().is_relative_to(root / 'src'):
                        continue
                    owner = next((parent for parent in target.resolve().parents
                                  if (parent / 'Cargo.toml').is_file()), None)
                    if owner == root:
                        return True
    except (OSError, ValueError, TypeError, AttributeError, tomllib.TOMLDecodeError):
        pass
    return False


def validate_scope(main_file: str, changes: dict, result: dict, tree: Path,
                   crate_root: Path, *, repository_scope=False) -> None:
    _safe_path(main_file)
    reasons = {item['path']: item['reason'] for item in result['changed_paths']}
    read_paths = set(result['read_paths'])
    missing_reads = []
    moves = exact_moves(changes)
    for path, change in changes.items():
        target = tree / _safe_path(path)
        if path.startswith('.codex/') or path.startswith('.git/') or (repository_scope and path == '.codex'):
            raise ValueError(f'禁止修改审查输入或 Git 路径：{path}')
        ignored = subprocess.run(['git', '-C', str(tree), 'check-ignore', '-q', '--', path],
                                 capture_output=True).returncode == 0
        if ignored:
            raise ValueError(f'被忽略的文件不可合入：{path}')
        if repository_scope and (target.is_symlink() or any(
                parent.is_symlink() for parent in target.parents
                if parent != tree and tree in parent.parents)):
            raise ValueError(f'改动路径是符号链接：{path}')
        try:
            target.resolve(strict=False).relative_to(tree.resolve() if repository_scope else crate_root.resolve())
        except ValueError as error:
            if repository_scope:
                raise ValueError(f'改动路径不属于当前仓库：{path}') from error
            if _direct_dependency_source(target, tree, crate_root):
                if not _evidence(reasons.get(path)):
                    raise ValueError(f'改动缺少理由：{path}')
                if path not in read_paths:
                    missing_reads.append(path)
                continue
            workspace = target.parent.resolve()
            workspace_manifest = workspace / 'Cargo.toml'
            try:
                workspace.relative_to(tree.resolve())
                crate_root.resolve().relative_to(workspace)
                workspace_data = tomllib.loads(workspace_manifest.read_text(encoding='utf-8'))
            except (ValueError, OSError, UnicodeError, tomllib.TOMLDecodeError):
                raise ValueError(f'改动路径不属于当前 crate：{path}') from error
            tracked = subprocess.run(['git', '-C', str(tree), 'ls-files', '--error-unmatch',
                                      '--', path], capture_output=True).returncode == 0
            if (target.name != 'Cargo.lock' or target.is_symlink()
                    or change['change'] != 'MODIFIED' or not tracked
                    or not isinstance(workspace_data.get('workspace'), dict)):
                raise ValueError(f'改动路径不属于当前 crate：{path}') from error
        if not _evidence(reasons.get(path)):
            raise ValueError(f'改动缺少理由：{path}')
        if path != main_file and change['change'] not in ('ADDED', 'MOVED_TO') and path not in read_paths:
            if moves.get(path) not in read_paths:
                missing_reads.append(path)
    if missing_reads:
        raise ValueError('跨文件改动缺少读取记录：' + ', '.join(sorted(missing_reads)))

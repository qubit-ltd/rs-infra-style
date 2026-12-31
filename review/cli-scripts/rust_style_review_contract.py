"""Project evidence and execution failures shared by review and recovery."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
import tomllib

from rust_style_review_merge import regular_destination, safe_path

CONTEXT_PROTOCOL = 2
EXCEPTION_CONFIG = '.infra/style/exceptions.toml'
COPYRIGHT_CONFIGS = ('.infra/style/copyright.toml', '.infra/style/analysis.toml')
INLINE_TEST_RULES = {'TEST-001', 'TEST-002'}


def pending_inline_test_moves(tree, path, logs, *, candidates=None):
    """Reuse accepted classifications against the exact post-edit source."""
    from rust_style_review_state import inline_test_ids

    for artifact in sorted(logs.glob('task-*.accepted.json'), reverse=True):
        if not regular_destination(logs.parent, artifact.relative_to(logs.parent).as_posix()):
            continue
        try:
            report = json.loads(artifact.read_text())
        except (OSError, ValueError):
            continue
        if report.get('main_file') == path and not report.get('org_repair'):
            break
    else:
        return []
    if (report.get('mode') != 'fix' or not (tree / path).is_file()
            or not regular_destination(tree, path)
            or not any(item['id'] in INLINE_TEST_RULES for item in report.get('findings', []))):
        return []
    digest = hashlib.sha256((tree / path).read_bytes()).hexdigest()
    if (report.get('inputs', {}).get(path) or {}).get('digest') != digest:
        return []
    if candidates is None:
        candidates = inline_test_ids(tree, path)
    positions = [(name, int(line)) for candidate in candidates
                 for _, name, line in [candidate.rsplit(':', 2)]]
    current_count = Counter(name for name, _ in positions)
    previous = [item for item in report['inline_tests'] if item['path'] == path]
    previous_count = Counter(item['function'] for item in previous)
    moves = {item['function']: item for item in previous
             if item['conclusion'] in ('MOVE_TO_ROOT_TESTS', 'MOVE_TO_SRC_TESTS')
             and previous_count[item['function']] == 1}
    return [{**moves[name], 'line': line} for name, line in sorted(positions, key=lambda item: item[1])
            if current_count[name] == 1 and name in moves]


def project_context(tree, path):
    """Expose exact project configuration, including hidden exception policies."""
    paths = []
    parent = Path(safe_path(path)).parent
    manifests = []
    while True:
        manifests.append((parent / 'Cargo.toml').as_posix())
        if parent == Path('.'):
            break
        parent = parent.parent
    for relative in dict.fromkeys((EXCEPTION_CONFIG, *COPYRIGHT_CONFIGS, '.infra/style/rustfmt.toml', *manifests)):
        if (tree / relative).exists():
            if not regular_destination(tree, relative) or not (tree / relative).is_file():
                raise ValueError(f'项目审查上下文不是普通文件：{relative}')
            paths.append(relative)
    required = []
    entries = []
    source = tree / safe_path(path)
    if EXCEPTION_CONFIG in paths:
        config = tomllib.loads((tree / EXCEPTION_CONFIG).read_text())
        entries = [item for item in config.get('exceptions', []) if item.get('path') == path]
        if entries or (source.is_file() and 'coverage' in source.read_text()):
            required.append(EXCEPTION_CONFIG)
    identity = {relative: hashlib.sha256((tree / relative).read_bytes()).hexdigest()
                for relative in paths}
    return {'paths': paths, 'required_reads': required,
            'identity': identity, 'protocol': CONTEXT_PROTOCOL,
            'exception_config': EXCEPTION_CONFIG if EXCEPTION_CONFIG in paths else None,
            'matching_exceptions': entries}


def _policy_companion_evidence(tree, path, worker):
    """Verify a rejected historical companion edit without accepting its report."""
    if not worker.get('errors', {}).get(path, '').startswith((
            '风格任务修改了非 Rust 文件或缺少配套 Rust 改动：',
            '风格修复无进展：', '续审未收敛：')):
        return None
    from rust_style_review_state import capture_state, diff_states
    from rust_style_review_paths import exception_path_companion, exact_moves
    logs = tree.parent / 'logs' / tree.name / 'v3'
    for journal in sorted(logs.glob('task-*.before.json'), reverse=True):
        try:
            if not regular_destination(tree.parent, journal.relative_to(tree.parent).as_posix()):
                return None
            task = json.loads(journal.read_text())
            if path not in (task.get('main_file'), task.get('original_main_file')):
                continue
            accepted = journal.with_name(journal.name.replace('.before.json', '.accepted.json'))
            artifact = journal.with_name(journal.name.replace('.before.json', '.json'))
            if accepted.exists() or not regular_destination(tree.parent, artifact.relative_to(tree.parent).as_posix()):
                return None
            result = json.loads(artifact.read_text())
            if (result.get('main_file') != path or result.get('unresolved')
                    or not result.get('rules') or any(r.get('status') == 'FAIL' for r in result['rules'])
                    or EXCEPTION_CONFIG not in result.get('read_paths', [])
                    or EXCEPTION_CONFIG not in {c.get('path') for c in result.get('changed_paths', [])}):
                return None
            changes = diff_states(task['before'], capture_state(tree, [EXCEPTION_CONFIG]))
            change = changes.get(EXCEPTION_CONFIG, {})
            digest = change.get('before', {}).get('digest', '')
            if not re.fullmatch(r'[0-9a-f]{64}', digest):
                return None
            snapshot = logs / 'source-snapshots' / (digest + '.bin')
            baseline = None
            if snapshot.exists():
                if not regular_destination(tree.parent, snapshot.relative_to(tree.parent).as_posix()):
                    return None
                baseline = snapshot.read_bytes()
            if exception_path_companion(changes, tree, baseline):
                return [digest, change['after']['digest'], sorted(exact_moves(changes).items())]
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return None
        return None
    return None


def revalidation_contract(tree, path, worker, report):
    """Identify new evidence that warrants exactly one semantic revalidation."""
    context = project_context(tree, path)
    findings = worker.get('findings', {}).get(path, [])
    ids = {item.get('id') for item in findings}
    scope = sorted((item['rule_id'], item['check_id'], item['status'])
                   for item in report.get('coverage', [])
                   if item.get('path') == path and item.get('rule_id') in ids
                   and item.get('check_id') == 'rule-coverage'
                   and item.get('status') == 'not_applicable')
    missing_context = False
    previous = worker.get('last_results', {}).get(path)
    if previous and context['required_reads'] and 'ATTR-003' in ids:
        try:
            artifact = Path(previous)
            if artifact.is_symlink():
                raise ValueError('result symlink')
            result = json.loads(artifact.read_text())
            missing_context = (result.get('main_file') == path and
                               (bool(set(context['required_reads']) - set(result.get('read_paths', [])))
                                or any((result.get('inputs', {}).get(p) or {}).get('digest') != context['identity'][p]
                                       for p in context['required_reads'])))
        except (OSError, ValueError, TypeError):
            pass
    companion = _policy_companion_evidence(tree, path, worker)
    semantic_rechecks = []
    coverage = {(item.get('path'), item.get('rule_id'), item.get('check_id')): item.get('status')
                for item in report.get('coverage', [])}
    errors = {(item.get('path'), item.get('rule_id'), item.get('check_id'))
              for item in report.get('diagnostics', []) if item.get('severity') == 'error'}
    for item in findings:
        match = re.match(r'^\[([a-z][a-z0-9-]*)\] ', item.get('evidence', ''))
        if match:
            check = (path, item.get('id'), match.group(1))
            if coverage.get(check) == 'needs_semantic_review' and check not in errors:
                semantic_rechecks.append(check)
    missing_read_correction = False
    blocked = worker.get('errors', {}).get(path, '').startswith(('风格修复无进展：', '续审未收敛：'))
    inline_test_retry = (blocked and bool(ids & INLINE_TEST_RULES) and bool(
        pending_inline_test_moves(tree, path, tree.parent / 'logs' / tree.name / 'v3')))
    if previous and blocked:
        try:
            artifact = Path(previous)
            runtime = tree.parent
            expected = runtime / 'logs' / tree.name / 'v3'
            artifact.relative_to(expected)
            log = artifact.with_suffix('.log')
            if not all(regular_destination(runtime, p.relative_to(runtime).as_posix())
                       and p.is_file() for p in (artifact, log)):
                raise ValueError('unsafe artifact')
            result = json.loads(artifact.read_text())
            text = log.read_text(errors='replace')
            for finding in result.get('unresolved', []):
                candidate = finding.get('path', '')
                if (result.get('main_file') == path and candidate.startswith('.codex/rust-style-dependencies/')
                        and candidate in text and '使用过期依赖上下文' in text
                        and regular_destination(tree, candidate) and not (tree / candidate).exists()):
                    missing_read_correction = True
                    break
        except (OSError, ValueError, TypeError):
            pass
    identity = [CONTEXT_PROTOCOL, context['identity'], scope]
    if companion:
        identity.append(companion)
    if missing_read_correction:
        identity.append('missing-dependency-read-correction-v1')
    if semantic_rechecks:
        identity.append(['disappeared-machine-error-v1', sorted(semantic_rechecks)])
    if inline_test_retry:
        identity.append('targeted-inline-test-migration-v1')
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return key, bool(scope or missing_context or companion or missing_read_correction
                     or semantic_rechecks or inline_test_retry)


WORKSPACE_ROUTING_TIMEOUT = 'workspace routing discovery timed out'


def workspace_routing_timed_out(text):
    last_line = text.rstrip().rpartition('\n')[2]
    return last_line.lower() == f'error: {WORKSPACE_ROUTING_TIMEOUT}'


class AgentExecutionError(RuntimeError):
    """A failed model invocation is not an unsuccessful source-code repair."""

    def __init__(self, code, log, text, detail=''):
        lowered = text.lower()
        self.kind = ('provider_rejection' if 'invalid prompt' in lowered and
                     ('usage policy' in lowered or 'flagged' in lowered)
                     else 'agent_execution')
        if workspace_routing_timed_out(text):
            self.kind = 'workspace_routing_timeout'
            detail = f'（Codex: {WORKSPACE_ROUTING_TIMEOUT}。检查当前网络和代理设置后可恢复运行）'
        self.code = code
        self.log = str(log)
        super().__init__(f'审查 agent 退出 {code}；执行失败类别：{self.kind}{detail}；现场与日志保留：{log}')

    def record(self):
        return {'kind': self.kind, 'exit_code': self.code, 'log': self.log}


def migrate_execution_failures(session, worker):
    """Recover one charged legacy provider failure from its original local log."""
    tree = Path(worker['tree'])
    runtime = tree.parent
    expected = runtime / 'logs' / tree.name / 'v3'
    changed = False
    for path, message in list(worker.get('errors', {}).items()):
        if not message.startswith('审查 agent 退出 ') or '执行失败类别：' in message:
            continue
        match = re.search(r'日志(?:保留)?[:：]\s*(.+\.log)$', message)
        if not match:
            continue
        log = Path(match[1])
        try:
            relative = log.relative_to(runtime).as_posix()
            log.relative_to(expected)
            if not regular_destination(runtime, relative) or not log.is_file():
                continue
            journal = log.with_suffix('.before.json')
            if not regular_destination(runtime, journal.relative_to(runtime).as_posix()) or not journal.is_file():
                continue
            before = json.loads(journal.read_text())
            if path not in (before.get('main_file'), before.get('original_main_file')):
                continue
            text = log.read_text(errors='replace')
        except (OSError, ValueError):
            continue
        failure = AgentExecutionError(1, log, text)
        if failure.kind != 'provider_rejection':
            continue
        identity = hashlib.sha256((str(log) + text).encode()).hexdigest()
        history = worker.setdefault('execution_failure_migrations', [])
        if any(item['identity'] == identity for item in history):
            continue
        attempts = session.setdefault('task_attempts', {})
        attempts[path] = max(0, attempts.get(path, 1) - 1)
        worker.setdefault('execution_failures', {})[path] = failure.record()
        executions = worker.setdefault('execution_attempts', {})
        executions[path] = executions.get(path, 0) + 1
        history.append({'path': path, 'identity': identity, 'previous_error': message})
        worker['errors'][path] = str(failure)
        changed = True
    return changed

"""Resumable Rust style tasks: review, integrate, align, parse, and merge back."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import subprocess
import tempfile
import threading
import traceback
import rust_style_review_config as config
from urllib.parse import quote, urlsplit, urlunsplit

from rust_style_review_engine import RULES, fingerprint, review_one, run_codex as _run_codex, install_inputs
import rust_style_review_standard as standard_source
from rust_style_review_state import rule_ids
from rust_style_review_manifest import rust_files
import rust_style_review_analysis as mechanical
from rust_style_review_recovery import recover_reviews
from rust_style_review_merge import git, safe_path, status_paths
from rust_style_review_checks import finalize_style
from rust_style_review_environment import DependencyRepairs, restore_integration_layout
from rust_style_review_writeback import merge_into_tree, write_back
from rust_style_review_state import _mask_comments_and_literals
from rust_style_review_context import INDEX, install_dependency_context

SESSION = 'session-v3.json'
ORG_REPAIR_POLICY = 1
ACTIVE_RUNTIME = None
AGENT_CALLS = []


def run_codex(command, log_path, prompt, env):
    model = command[command.index('--model') + 1] if '--model' in command else None
    AGENT_CALLS.append((log_path, model))
    return _run_codex(command, log_path, prompt, env)


def proxy_environment(enabled: bool | None):
    env = dict(os.environ)
    if enabled is None:
        return env
    if not enabled:
        for name in ('http_proxy', 'https_proxy', 'all_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
            env.pop(name, None)
        return env
    config = Path.home() / '.cursor/cli-proxy.json'
    if config.is_file():
        try:
            data = json.loads(config.read_text())
            settings = data.get('proxy', {})
            if settings.get('enabled') and settings.get('url'):
                url = settings['url']
                if settings.get('username') and settings.get('password'):
                    parts = urlsplit(url)
                    auth = f"{quote(settings['username'])}:{quote(settings['password'])}@"
                    url = urlunsplit((parts.scheme, auth + parts.netloc, parts.path, parts.query, parts.fragment))
                for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
                    env[name] = url
                if data.get('no_proxy'):
                    env['NO_PROXY'] = env['no_proxy'] = ','.join(data['no_proxy'])
        except (OSError, ValueError, TypeError, KeyError):
            print('代理配置无法读取，沿用现有环境。', file=sys.stderr)
    return env


def save_session(runtime: Path, session: dict) -> None:
    target = runtime / SESSION
    if target.is_symlink():
        raise ValueError('恢复记录不能是符号链接')
    temporary = runtime / f'.session-v3-{os.getpid()}-{threading.get_ident()}.json'
    with temporary.open('x') as output:
        json.dump(session, output, ensure_ascii=False, indent=2)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(target)


def rust_changes(tree: Path) -> set[str]:
    return {path for path in status_paths(tree)
            if path.endswith('.rs') and not path.startswith('.codex/')}


def style_changes(tree: Path) -> set[str]:
    return {path for path in status_paths(tree)
            if (path.endswith(('.rs', '.stderr')) or path == '.infra/style/exceptions.toml')
            and not path.startswith('.codex/')}


def _selection(session):
    return session.get('selection_mode', 'all') == 'analyzer_errors'


def _dirty_seed(session, tree):
    seed_path = session.get('seed_integration')
    if not _selection(session) or not seed_path or session.get('legacy'):
        return None
    seed = Path(seed_path)
    return seed if seed != tree else None


def _changes(session, tree):
    if not _selection(session):
        return style_changes(tree)
    changed = set(status_paths(tree))
    seed = _dirty_seed(session, tree)
    if seed is None:
        return changed
    # Worker and integration trees start from the caller's working copy, not
    # from HEAD alone. Include seed paths so a return to HEAD counts as an edit.
    candidates = changed | set(status_paths(seed))
    before = fingerprint(seed, candidates)
    after = fingerprint(tree, candidates)
    return {path for path in candidates if before[path] != after[path]}


def _project_paths(tree):
    # Unrelated tracked symlinks/submodules are not ordinary review inputs.
    # Actual changes remain in _changes and pass the existing safety checks.
    raw = git(tree, 'ls-files', '--cached', '--others', '--exclude-standard', '-z')
    selected = set()
    for item in raw.split(b'\0'):
        if not item or os.fsdecode(item).startswith(('.codex/', '.worktree/')):
            continue
        relative = safe_path(os.fsdecode(item))
        source = tree / relative
        if (source.is_file() and not source.is_symlink()
                and not any(parent.is_symlink() for parent in source.parents
                            if tree in parent.parents)):
            selected.add(relative)
    return selected


def _error_paths(report):
    return {item['path'] for item in report['diagnostics'] if item['severity'] == 'error'}


def _selection_sources(session, tree):
    paths = set(session.get('initial_scan_paths', []))
    scopes = [tree / path for path in session.get('requested_scopes', [])]
    if scopes:
        paths.update(_files(tree, scopes))
    paths.update(path for path in _changes(session, tree) if path.endswith('.rs'))
    return {path for path in paths if (tree / path).is_file()}


def _type_count(tree, path):
    source = tree / path
    if not source.is_file():
        return 0
    code = _mask_comments_and_literals(source.read_text())
    return len(re.findall(r'\b(?:struct|enum|trait|type)\s+(?:r#)?[A-Za-z_]\w*', code))


def _validate_tree(runtime: Path, tree: Path, head: str, *, worker=False, repo=None) -> None:
    relocated = not worker and restore_integration_layout(runtime, tree, repo, head)
    if ((not relocated and (tree.is_symlink() or tree.resolve().parent != runtime.resolve()))
            or tree.parent != runtime
            or (worker and not re.fullmatch(r'worker-[1-9][0-9]*', tree.name))):
        raise ValueError(f'工作树路径不合法：{tree}')
    if (not tree.is_dir() or Path(os.fsdecode(git(tree, 'rev-parse', '--show-toplevel')).strip()).resolve() != tree.resolve()
            or git(tree, 'rev-parse', 'HEAD').decode().strip() != head):
        raise ValueError(f'工作树缺失、归属或 HEAD 不符：{tree}')
    if repo is not None:
        common = lambda directory: Path(os.fsdecode(git(directory, 'rev-parse', '--path-format=absolute', '--git-common-dir')).strip()).resolve()
        if common(tree) != common(Path(repo)):
            raise ValueError(f'工作树不属于原始仓库：{tree}')
    if git(tree, 'diff', '--cached', '--binary'):
        raise ValueError(f'隔离 worker 含暂存变更，保留现场：{tree}')


def _legacy_results(logs: Path) -> list[dict]:
    results = []
    candidates = {}
    for path in logs.glob('session-*.json'):
        match = re.fullmatch(r'session-([0-9]+)(\.validated)?\.json', path.name)
        if match:
            number = int(match[1])
            if number not in candidates or match[2]:
                candidates[number] = path
    for number in sorted(candidates):
        try:
            result = json.loads(candidates[number].read_text())
        except (OSError, ValueError):
            continue
        if isinstance(result, dict) and isinstance(result.get('main_file'), str):
            result['_legacy_artifact'] = str(candidates[number])
            results.append(result)
    return results


def read_legacy_session(runtime: Path) -> dict:
    """Read the old manifest and all surviving edits without touching the run."""
    runtime = runtime.resolve()
    old = json.loads((runtime / 'manifest.json').read_text())
    repo = Path(old['repo']).resolve()
    head = old['head']
    if not isinstance(old.get('workers'), list) or not old['workers'] or len(old['workers']) != len(old['groups']):
        raise ValueError('旧 worker 分组记录不完整')
    workers = []
    for number, (directory, group) in enumerate(zip(old['workers'], old['groups']), 1):
        tree = Path(directory)
        _validate_tree(runtime, tree, head, worker=True, repo=repo)
        if tree != runtime / f'worker-{number}':
            raise ValueError(f'worker 路径与编号不符：{tree}')
        planned = list(dict.fromkeys(safe_path(path) for path in group))
        approved = style_changes(tree)
        latest = {}
        for result in _legacy_results(runtime / 'logs' / tree.name):
            path = safe_path(result['main_file'])
            latest[path] = result
            for change in result.get('changed_paths', []):
                changed = safe_path(change['path'])
                if changed.endswith('.rs') and changed not in planned:
                    planned.append(changed)
        for path in sorted(approved):
            if path.endswith('.rs') and path not in planned:
                planned.append(path)
        done, inputs, provenance = [], {}, {}
        for path, result in latest.items():
            unresolved = [item for item in result.get('unresolved', []) if item.get('id') != 'VERIFY-001']
            failed = [item for item in result.get('rules', [])
                      if item.get('id') != 'VERIFY-001' and item.get('status') == 'FAIL']
            current_authority = (result.get('rules_digest') == standard_source.digest()
                                 and result.get('rules_source') == standard_source.provenance()
                                 and {item.get('id') for item in result.get('rules', [])}
                                     == rule_ids(RULES))
            if current_authority and not unresolved and not failed and result.get('rules') and path in planned:
                done.append(path)
                read = [safe_path(value) for value in result.get('read_paths', [])
                        if not value.startswith('.codex/')]
                inputs[path] = fingerprint(tree, [path, *read])
                provenance[path] = {
                    'accepted_path': result['_legacy_artifact'],
                    'rule_ids': sorted(item['id'] for item in result['rules']),
                    'rules_digest': result['rules_digest'], 'rules_source': result['rules_source'],
                    'review_protocol': 'legacy'}
        pending = [path for path in planned if path not in done and (tree / path).is_file()]
        workers.append({'tree': str(tree), 'pending': pending, 'done': sorted(done),
                        'approved': sorted(approved), 'inputs': inputs, 'findings': {}, 'errors': {},
                        'review_provenance': provenance})
    integration = Path(old['integration'])
    _validate_tree(runtime, integration, head, repo=repo)
    return {'version': 3, 'legacy': True, 'repo': str(repo), 'head': head,
            'integration': str(integration), 'seed_integration': str(integration),
            'workers': workers, 'parallel': old.get('parallel', len(workers)), 'phase': 'reviewing',
            'rules_digest': standard_source.digest(),
            'rules_source': standard_source.provenance(),
            'legacy_provenance': '保留旧协议的改动；缺少当前完整规范来源和规则覆盖证明的历史完成项重新排队。'}


def _prune_out_of_scope_paths(worker: dict, tree: Path) -> int:
    """Drop stale resume entries that are no longer project Cargo sources."""
    source_paths = set(rust_files(tree))

    def eligible(path):
        if not isinstance(path, str) or path.startswith(('.codex/', '.worktree/')):
            return False
        # Keep historical task/migration records, including newly created files
        # that were reviewed and subsequently moved by another task.
        return not path.endswith('.rs') or path in source_paths or not (tree / path).exists()

    removed = 0
    for field in ('pending', 'done', 'approved', 'skipped', 'session_changed_paths'):
        values = worker.get(field)
        if isinstance(values, list):
            kept = [path for path in values if eligible(path)]
            removed += len(values) - len(kept)
            worker[field] = kept
    for field in ('inputs', 'findings', 'errors', 'requeued_by'):
        values = worker.get(field)
        if isinstance(values, dict):
            stale = [path for path in values if not eligible(path)]
            removed += len(stale)
            for path in stale:
                del values[path]
    return removed


def _check_codex_sandbox(runtime: Path, repo: Path, env: dict | None) -> None:
    """Fail before agent calls when this host cannot create Codex's read-only sandbox."""
    log = runtime / 'logs' / 'preflight' / 'codex-sandbox.log'
    log.parent.mkdir(parents=True, exist_ok=True)
    command = ['codex', '-c', 'sandbox_mode="read-only"', 'sandbox', 'true']
    try:
        result = subprocess.run(command, cwd=repo, env=env, capture_output=True)
        details = result.stdout + result.stderr
        log.write_bytes(details)
    except OSError as error:
        log.write_text(str(error) + '\n', encoding='utf-8')
        raise RuntimeError(f'Codex read-only sandbox 探测无法启动；日志：{log}') from error
    if result.returncode:
        detail = details.decode(errors='replace').strip()[-2000:]
        raise RuntimeError(f'Codex read-only sandbox 探测失败：{detail}；日志：{log}')


def _check_review_context(tree: Path) -> None:
    """Require the toolchain sources before spending model calls on their attributes."""
    install_dependency_context(tree)
    standard = json.loads((tree / INDEX).read_text())['standard_library']
    if not standard.get('root'):
        compiler = standard.get('compiler')
        toolchain = Path(compiler).parent.parent.name if compiler else '<项目工具链>'
        raise RuntimeError(f'审查上下文缺少项目标准库源码：{standard.get("missing")}；'
                           f'请先运行 rustup component add rust-src --toolchain {toolchain}，再 resume；'
                           f'索引：{tree / INDEX}')


def load_session(runtime: Path) -> dict:
    runtime = runtime.resolve()
    target = runtime / SESSION
    if not target.exists():
        return read_legacy_session(runtime)
    if target.is_symlink():
        raise ValueError('恢复记录不能是符号链接')
    session = json.loads(target.read_text())
    if session.get('version') != 3:
        raise ValueError('未知恢复记录版本')
    checkpoints = runtime / 'resume-checkpoints'
    if checkpoints.is_symlink():
        raise ValueError('恢复检查点目录不能是符号链接')
    checkpoints.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='wb', dir=checkpoints, prefix='session-', suffix='.json', delete=False) as backup:
        backup.write(target.read_bytes())
    standard_source.prepare(runtime, session=session, announce=False)
    for worker in session['workers']:
        tree = Path(worker['tree'])
        _validate_tree(runtime, tree, session['head'], worker=True, repo=session['repo'])
        standard_source.restore_inputs(runtime, tree)
    changed = False
    rules_digest = standard_source.digest()
    if session.get('rules_digest') != rules_digest:
        session.setdefault('rules_history', []).append({
            'digest': session.get('rules_digest'), 'source': session.get('rules_source'),
            'reason': 'resume 沿用运行目录中已核验的规范快照，不自动采用新的 main'})
        session['rules_digest'] = rules_digest
    for worker in session['workers']:
        tree = Path(worker['tree'])
        _validate_tree(runtime, tree, session['head'], worker=True, repo=session['repo'])
        context = tree / '.codex/rust-style-dependencies/index.json'
        if context.exists() or context.is_symlink():
            # Validate completed reviews against refreshed external sources,
            # including a completed session about to return without new work.
            install_dependency_context(tree)
    recovery = recover_reviews(session, runtime, recheck_context=False)
    if recovery['restored']:
        saved = session.setdefault('progress_recovery', {'total_restored': 0})
        saved['total_restored'] += recovery['restored']
        saved['latest'] = recovery
        print(f'恢复历史有效审查：{recovery["restored"]} 项；保留每项原规范版本，不冒充新增规则已审。', flush=True)
    pruned = (0 if _selection(session) else sum(
        _prune_out_of_scope_paths(worker, Path(worker['tree']))
        for worker in session['workers']))
    if pruned:
        changed = True
        print(f'按 Cargo target 清单清理旧 session 中的越界路径：{pruned} 项；有效审查任务与进度已保留。',
              flush=True)
    for worker in session['workers']:
        from rust_style_review_tasks import reconcile_tasks
        changed = reconcile_tasks(session, worker) or changed
        tree = Path(worker['tree'])
        approved = set(worker.get('approved', []))
        queued = set(worker['pending']) | set(worker['done'])
        for path in list(worker.get('findings', {})):
            source = tree / safe_path(path)
            if (path in approved and path not in queued
                    and (not source.is_file() or source.is_symlink())):
                worker['findings'].pop(path, None)
                worker.get('errors', {}).pop(path, None)
                changed = True
        for path in worker.get('findings', {}):
            if session.get('mode', 'fix') == 'fix' and path in worker['done']:
                worker['done'].remove(path)
                changed = True
            if (session.get('mode', 'fix') == 'fix' and (tree / path).is_file()
                    and path not in worker['pending']):
                worker['pending'].append(path)
                changed = True
    coordinator = session.get('repair_coordinator', {})
    current_round = coordinator.get('current')
    if current_round:
        _validate_tree(runtime, Path(current_round['base_tree']), session['head'], repo=session['repo'])
        _verify_round_base(current_round)
        for worker in current_round['workers']:
            _validate_tree(runtime, Path(worker['tree']), session['head'], worker=True, repo=session['repo'])
            standard_source.restore_inputs(runtime, Path(worker['tree']))
        recover_reviews({**session, 'workers': current_round['workers'], 'legacy': False},
                        runtime, recheck_context=False)
        if any(worker['pending'] or worker['errors']
               for worker in current_round['workers'][:current_round.get('next_worker', 0)]):
            raise RuntimeError('已合并轮次 worker 的接受记录失效；保留现场，拒绝重复修复或跳过新改动')
        if any(worker['pending'] or worker['errors'] for worker in current_round['workers']):
            current_round['phase'] = 'reviewing'
    if changed:
        session['phase'] = 'reviewing'
        session.pop('integrated_fingerprint', None)
    alignment = [item for item in session.get('final_style', {}).get('commands', [])
                 if item.get('name') == 'alignment']
    if alignment and alignment[-1].get('exit_code') != 0:
        # Older versions could accept post-style Clippy failure as a warning.
        # Preserve accepted review/integration work, but require full alignment.
        session.pop('checked_fingerprint', None)
        if not changed:
            session['phase'] = 'alignment'
    session['rules_digest'] = rules_digest
    session['rules_source'] = standard_source.provenance()
    _validate_tree(runtime, Path(session['integration']), session['head'], repo=session['repo'])
    _validate_tree(runtime, Path(session.get('seed_integration', session['integration'])),
                   session['head'], repo=session['repo'])
    return session


def _files(repo: Path, requested: list[Path]) -> list[str]:
    return [path for path in rust_files(repo)
            if any(repo / path == scope or scope in (repo / path).parents for scope in requested)]


def _seed(repo: Path, tree: Path) -> None:
    # Copy caller changes into isolated worktrees. The caller's index stays untouched.
    for path in status_paths(repo):
        source, target = repo / path, tree / path
        if source.is_symlink() or target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                                             if parent != tree and tree in parent.parents):
            raise ValueError(f'不能复制符号链接工作树路径：{path}')
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        elif not source.exists() and target.is_file():
            target.unlink()


def new_session(repo: Path, paths: list[str], runtime: Path, parallel: int) -> dict:
    standard_source.save_snapshot(runtime)
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    groups = [paths[index::min(parallel, len(paths))] for index in range(min(parallel, len(paths)))]
    integration = runtime / 'integration'
    workers = []
    for name in ['integration', *[f'worker-{index}' for index in range(1, len(groups) + 1)]]:
        tree = runtime / name
        git(repo, 'worktree', 'add', '--detach', str(tree), head)
        _seed(repo, tree)
    for index, group in enumerate(groups, 1):
        workers.append({'tree': str(runtime / f'worker-{index}'), 'pending': group,
                        'done': [], 'approved': [], 'inputs': {}, 'findings': {}, 'errors': {}})
    return {'version': 3, 'legacy': False, 'repo': str(repo), 'head': head,
            'integration': str(integration), 'seed_integration': str(integration),
            'workers': workers, 'parallel': parallel, 'phase': 'reviewing',
            'rules_digest': standard_source.digest(), 'org_repair_policy': ORG_REPAIR_POLICY}


def _require_complete_analysis(report):
    blockers = list(report.get('blocked', []))
    blockers.extend(item for item in report.get('coverage', []) if item.get('status') == 'blocked')
    if blockers or report.get('exit_code') == 2:
        raise RuntimeError('确定性分析未完成：' + json.dumps(blockers, ensure_ascii=False))


def _scan(worker, tree, runtime, *, env=None, session=None, changed=()):
    """Keep machine evidence separate from accepted agent reports."""
    selected = (set(worker['pending']) | set(worker['done'])
                | set(worker.get('approved', [])) | set(changed))
    if session and _selection(session):
        selected = {path for path in selected if path.endswith('.rs') and (tree / path).is_file()}
    else:
        selected.intersection_update(set(rust_files(tree)) | set(changed))
        selected = {path for path in selected if path.endswith('.rs') and (tree / path).is_file()}
    report = mechanical.analyze(tree, selected, runtime / 'analysis' / tree.name, env=env)
    worker['mechanical_analysis'] = report
    _require_complete_analysis(report)
    if session and _selection(session):
        session['hit_history'] = sorted(set(session.get('hit_history', [])) | _error_paths(report))
    return report


def _combine_findings(*groups):
    found = {}
    for group in groups:
        for item in group:
            found[(item.get('id'), item.get('path'), item.get('evidence'))] = item
    return list(found.values())


def _refresh_resolved_machine_findings(worker, report):
    """Drop only named machine subchecks now explicitly passed or inapplicable."""
    resolved = {(item['path'], item['rule_id'], item['check_id'])
                for item in report.get('coverage', [])
                if item.get('status') in ('pass', 'not_applicable')}
    removed = 0
    for path, findings in list(worker.get('findings', {}).items()):
        remaining = []
        for item in findings:
            check = re.match(r'^\[([a-z][a-z0-9-]*)\] ', item.get('evidence', ''))
            if check and (path, item.get('id'), check[1]) in resolved:
                removed += 1
            else:
                remaining.append(item)
        remaining = _combine_findings(remaining, mechanical.repair_findings(report, path))
        if remaining:
            worker['findings'][path] = remaining
        else:
            worker['findings'].pop(path, None)
    return removed


def retry_blocked(session, reason, *, org_policy=None):
    """Grant a finite, audited retry batch; identical requests are idempotent."""
    reason = reason.strip()
    if not reason:
        raise ValueError('--retry-blocked 必须说明已修正的根因')
    history = session.get('task_retry_history', [])
    batch = session.get('task_attempt_limit', config.max_retries() + 1)
    paths = []
    current = session.get('repair_coordinator', {}).get('current') or {}
    workers = [*session['workers'], *current.get('workers', [])]
    for worker in workers:
        for path in worker['pending']:
            if not worker.get('errors', {}).get(path, '').startswith(('风格修复无进展：', '续审未收敛：')):
                continue
            if org_policy is not None and (path in worker.get('org_repairs', {}) or not any(
                    item.get('id') == 'ORG-001' for item in worker.get('findings', {}).get(path, []))):
                continue
            if any(item['path'] == path and (item['reason'] == reason or
                   (org_policy is not None and item.get('org_repair_policy') == org_policy))
                   for item in history):
                continue
            attempts = session.get('task_attempts', {}).get(path, 0)
            refresh = session.get('task_refresh_allowance', {}).get(path, 0)
            allowances = session.setdefault('task_retry_allowance', {})
            allowances[path] = max(allowances.get(path, 0), attempts - refresh)
            epochs = session.setdefault('task_retry_epochs', {})
            epochs[path] = epochs.get(path, 0) + 1
            entry = {'path': path, 'reason': reason, 'attempts_before': attempts,
                     'attempt_limit': batch + refresh + allowances[path],
                     'epoch': epochs[path], 'previous_error': worker['errors'][path]}
            if org_policy is not None:
                entry['org_repair_policy'] = org_policy
            session.setdefault('task_retry_history', []).append(entry)
            history = session['task_retry_history']
            paths.append(path)
    return paths


def _resume_blocked_tasks(session, runtime, reason):
    upgraded = (session.get('mode', 'fix') == 'fix'
                and session.get('org_repair_policy', 0) < ORG_REPAIR_POLICY)
    if reason is not None:
        retried = retry_blocked(session, reason)
        print(f'显式恢复风格阻塞任务：{len(retried)} 个；历史调用和诊断保留', flush=True)
    elif upgraded:
        retried = retry_blocked(session, '已启用 ORG-001 定向迁移和全文复核',
                                org_policy=ORG_REPAIR_POLICY)
        if retried:
            print(f'ORG-001 修复策略升级，已追加一批调用额度：{"、".join(retried)}', flush=True)
    if upgraded:
        session['org_repair_policy'] = ORG_REPAIR_POLICY
    if reason is not None or upgraded:
        save_session(runtime, session)


def _worker(session, worker, runtime, lock, model, env, mode):
    """Execute only centrally assigned tasks; accepted context never schedules work."""
    tree = Path(worker['tree'])
    from rust_style_review_tasks import reconcile_tasks
    from rust_style_review_contract import AgentExecutionError, revalidation_contract, migrate_execution_failures
    try:
        with lock:
            migrated = migrate_execution_failures(session, worker)
            if reconcile_tasks(session, worker) or migrated:
                save_session(runtime, session)
    except (OSError, ValueError, RuntimeError) as error:
        with lock:
            worker['errors']['<task-reconciliation>'] = str(error)
            save_session(runtime, session)
        return
    worker['errors'].pop('<task-reconciliation>', None)
    if not worker['pending']:
        return
    max_attempts = session.setdefault('task_attempt_limit', config.max_retries() + 1)
    attempts = session.setdefault('task_attempts', {})
    try:
        report = _scan(worker, tree, runtime, env=env, session=session)
        with lock:
            if _refresh_resolved_machine_findings(worker, report):
                recovery = recover_reviews({**session, 'workers': [worker]}, runtime,
                                           recheck_context=False)
                print(f'  {tree.name} 机械诊断已刷新；恢复有效审查 {recovery["restored"]} 项', flush=True)
                for pending_path in worker['pending']:
                    if (not worker.get('findings', {}).get(pending_path)
                            and recovery['workers'][0]['rejected_paths'].get(pending_path)
                            == 'later_unaccepted_report'):
                        # One extra validation for a changed mechanical contract.
                        # Preserve attempts and state history; never replenish on resume.
                        session.setdefault('task_refresh_allowance', {}).setdefault(pending_path, 1)
                save_session(runtime, session)
        worker['pending'] = mechanical.prioritize(worker['pending'], report)
    except (OSError, ValueError, RuntimeError) as error:
        with lock:
            worker['errors']['<mechanical-analysis>'] = str(error)
            save_session(runtime, session)
        return
    worker['errors'].pop('<mechanical-analysis>', None)

    def refresh_mechanical(changed):
        nonlocal report
        report = _scan(worker, tree, runtime, env=env, session=session, changed=changed)
        return report

    blocked = set()
    while worker['pending']:
        try:
            with lock:
                if reconcile_tasks(session, worker):
                    save_session(runtime, session)
        except (OSError, ValueError, RuntimeError) as error:
            with lock:
                worker['errors']['<task-reconciliation>'] = str(error)
                save_session(runtime, session)
            break
        path = next((item for item in worker['pending'] if item not in blocked), None)
        if path is None:
            break
        if not (tree / path).is_file():
            with lock:
                worker['pending'].remove(path)
                worker.setdefault('skipped', []).append(path)
                print(f'  {tree.name} 跳过已删除或移动：{path}', flush=True)
                worker.get('findings', {}).pop(path, None)
                save_session(runtime, session)
            continue
        previous_findings = _combine_findings(worker['findings'].get(path, []),
                                              mechanical.repair_findings(report, path))
        before_paths = (_project_paths(tree) if _selection(session) else
                        style_changes(tree) | set(_files(tree, [tree])))
        before_paths.update(worker['pending'], worker['done'])
        relevant = fingerprint(tree, before_paths | set(worker['inputs'].get(path, {})))
        before = {relative: record for relative, record in relevant.items() if relative in before_paths}
        contract, needs_revalidation = revalidation_contract(tree, path, worker, report)
        org_findings = [item for item in previous_findings if item.get('id') == 'ORG-001']
        org_state = worker.get('org_repairs', {}).get(path, {})
        finding_state = sorted(json.dumps([item.get('id'), item.get('path', path),
                                           item.get('line'), item.get('column')])
                               for item in previous_findings)
        signature_inputs = [finding_state, relevant, contract]
        epoch = session.get('task_retry_epochs', {}).get(path, 0)
        stalled_inputs = org_state.get('stalled_inputs')
        if (mode == 'fix' and stalled_inputs is not None and org_state.get('epoch') == epoch
                and stalled_inputs == fingerprint(tree, stalled_inputs)):
            blocked.add(path)
            continue
        if epoch:
            signature_inputs.append(epoch)
        signature = hashlib.sha256(json.dumps(signature_inputs, sort_keys=True).encode()).hexdigest()
        with lock:
            seen = session.setdefault('task_states', {}).setdefault(path, [])
            fresh_assessment = False
            contracts = session.setdefault('task_contracts', {}).setdefault(path, [])
            if (needs_revalidation and contract not in contracts
                    and worker.get('errors', {}).get(path, '').startswith(('风格修复无进展：', '续审未收敛：',
                        '风格任务修改了非 Rust 文件或缺少配套 Rust 改动：'))):
                contracts.append(contract)
                allowances = session.setdefault('task_refresh_allowance', {})
                allowances[path] = allowances.get(path, 0) + 1
                worker.setdefault('contract_revalidations', []).append({'path': path, 'contract': contract})
                # A newly established contract permits one fresh assessment even
                # when the previous input signature was already exhausted.
                fresh_assessment = True
            refresh_allowance = session.get('task_refresh_allowance', {}).get(path, 0)
            retry_allowance = session.get('task_retry_allowance', {}).get(path, 0)
            current_round = session.get('repair_coordinator', {}).get('current') or {}
            fresh = current_round.setdefault('first_assessments', [])
            if (any(item is worker for item in current_round.get('workers', []))
                    and path not in fresh and not worker.get('last_results', {}).get(path)
                    and attempts.get(path, 0) >= max_attempts + refresh_allowance + retry_allowance):
                # The merged file is a new input. Permit one assessment in this
                # round even if earlier workers exhausted the path's budget.
                # Persist the grant before invoking the agent, so resume cannot
                # replenish it and a repeated state still stops further retries.
                fresh.append(path)
                allowances = session.setdefault('task_refresh_allowance', {})
                allowances[path] = attempts[path] - max_attempts - retry_allowance + 1
                refresh_allowance = allowances[path]
                fresh_assessment = True
                save_session(runtime, session)
            remaining = max_attempts + refresh_allowance + retry_allowance - attempts.get(path, 0)
            org_repair = (mode == 'fix' and bool(org_findings) and remaining >= 2
                          and org_state.get('phase') != 'full_review')
            # A scoped repair is never a full review. Keep their state hashes
            # distinct while preserving legacy hashes for other tasks.
            if org_repair or org_state:
                phase = 'org-repair' if org_repair else 'org-full-review'
                if org_repair and org_state.get('phase') == 'repair_retry':
                    phase = 'org-repair-retry'
                signature = hashlib.sha256(f'{signature}:{phase}'.encode()).hexdigest()
            repeated = not fresh_assessment and signature in seen
            if repeated or remaining <= 0:
                evidence = '；'.join(f'{item.get("id", "未知")}：{item.get("evidence", "")}'
                                    for item in previous_findings)
                reason = '风格修复无进展' if repeated or worker.get('no_progress', {}).get(path) else '续审未收敛'
                worker['errors'][path] = (f'{reason}：{path}；首次修正及 {max_attempts - 1} 次重试为调用上限；'
                    f'机械诊断失效后的额外验收额度 {refresh_allowance} 次；显式恢复追加额度 {retry_allowance} 次；'
                    f'仍有未解决项；规则与证据：{evidence}；审查记录：'
                    f'{worker.get("last_results", {}).get(path, runtime / "logs" / tree.name / "v3")}；'
                    '跨轮次与 resume 共用调用状态，保留任务与现场。'
                    + ('机械诊断仍存在；agent 的 PASS 或误报解释不能撤销扫描结果。'
                       '请核对诊断命中符号与审查记录中的实际回应；存在分歧须保留争议并核实规则依据，'
                       '不要仅增加重试次数。' if mechanical.repair_findings(report, path) else ''))
                blocked.add(path)
                save_session(runtime, session)
                continue
            # Charge before the call, including interrupted/invalid responses.
            attempts[path] = attempts.get(path, 0) + 1
            save_session(runtime, session)
        try:
            worker_findings = org_findings if org_repair else previous_findings
            if org_repair and org_state.get('targets'):
                worker_findings = [*org_findings, *(
                    {'id': 'ORG-001', 'path': item['source'],
                     'evidence': f'待迁移 {item["symbol"]} → {item["owner"]}，模块入口 {item["module_entry"]}'}
                    for item in org_state['targets'] if item['status'] == 'PENDING')]
                if org_state.get('phase') == 'repair_retry' or org_state.get('stalled_inputs'):
                    worker_findings.append({'id': 'ORG-001', 'path': path,
                        'evidence': '前一轮已定位目标但未完成。先形成并实际应用小补丁到工作树。'
                                    '优先在目标类型原本所在的模块下建所有者文件，必要时纠正此前推测的目标路径。'})
            result = review_one(tree, path, runtime / 'logs' / tree.name / 'v3',
                run_agent=run_codex, model=model, env=env, mode=mode,
                repair_findings=worker_findings if mode == 'fix' else None,
                mechanical_report=report, refresh_mechanical=refresh_mechanical,
                **({'org_repair': True} if org_repair else
                   {'org_review_targets': org_state.get('targets', [])} if org_state else {}),
                **({'repository_scope': True} if _selection(session) else {}))
            refresh_mechanical(result['changes'])
            reported = result.get('findings', result['unresolved'])
            deferred = ([item for item in previous_findings if item.get('id') != 'ORG-001']
                        if org_repair else [])
            findings = _combine_findings(reported, deferred, mechanical.repair_findings(report, path))
            after = fingerprint(tree, set(before) | _changes(session, tree))
            actual = {item for item in before.keys() | after.keys()
                      if before.get(item) != after.get(item)}
        except (OSError, ValueError, RuntimeError) as error:
            with lock:
                after = fingerprint(tree, set(before) | _changes(session, tree))
                partial = {item for item in before.keys() | after.keys()
                           if before.get(item) != after.get(item)}
                worker['approved'] = sorted(set(worker['approved']) | partial)
                if isinstance(error, AgentExecutionError):
                    attempts[path] = max(0, attempts.get(path, 1) - 1)
                    worker.setdefault('execution_failures', {})[path] = error.record()
                    executions = worker.setdefault('execution_attempts', {})
                    executions[path] = executions.get(path, 0) + 1
                worker['errors'][path] = str(error)
                save_session(runtime, session)
            break
        with lock:
            session.setdefault('task_states', {}).setdefault(path, []).append(signature)
            worker['pending'].remove(path)
            if mode == 'fix' and (findings or org_repair):
                worker['pending'].append(path)
            elif path not in worker['done']:
                worker['done'].append(path)
            worker['errors'].pop(path, None)
            worker.get('execution_failures', {}).pop(path, None)
            worker.get('requeued_by', {}).pop(path, None)
            worker['inputs'][path] = result['inputs']
            if findings:
                worker['findings'][path] = findings
            else:
                worker['findings'].pop(path, None)
            worker['approved'] = sorted(set(worker['approved']) | set(result['changes']) | actual)
            worker['session_changed_paths'] = sorted(actual)
            worker.setdefault('last_results', {})[path] = str(result.get('result_path', runtime / 'logs' / tree.name / 'v3'))
            worker.setdefault('no_progress', {})[path] = (not actual and findings == previous_findings)
            if org_repair:
                targets = result['org_targets']
                pending_targets = [item for item in targets if item['status'] == 'PENDING']
                previous_targets = {(item['source'], item['symbol'])
                                    for item in org_state.get('targets', [])
                                    if item['status'] == 'PENDING'}
                moved_targets = {(item['source'], item['symbol']) for item in result['org_moves']}
                progressed = bool(previous_targets & moved_targets if previous_targets else moved_targets)
                recorded = {(item['source'], item['symbol']): item
                            for item in org_state.get('targets', []) if item['status'] == 'MOVED'}
                recorded.update({(item['source'], item['symbol']): item for item in targets})
                worker.setdefault('org_repairs', {})[path] = {
                    'phase': 'repair' if pending_targets else 'full_review',
                    'targets': list(recorded.values())}
                if (pending_targets and not progressed and remaining >= 3
                        and org_state.get('phase') != 'repair_retry' and not org_state.get('stalled_inputs')):
                    worker['org_repairs'][path]['phase'] = 'repair_retry'
                elif pending_targets and not progressed:
                    details = '、'.join(f'{item["symbol"]} → {item["owner"]}' for item in pending_targets)
                    worker['no_progress'][path] = True
                    worker['errors'][path] = (
                        f'风格修复无进展：{path}；ORG-001 未迁移：{details}；'
                        f'审查记录：{worker["last_results"][path]}')
                    worker['org_repairs'][path].update(
                        epoch=epoch,
                        stalled_inputs=fingerprint(tree, {
                            path, *(item[key] for item in pending_targets
                                    for key in ('source', 'owner', 'module_entry'))}))
                    blocked.add(path)
            else:
                worker.get('org_repairs', {}).pop(path, None)
            save_session(runtime, session)
            print(f'  {tree.name} {"已修改" if actual else "无改动"}：{path}', flush=True)
            for changed_path in sorted(actual):
                print(f'    本次改动：{changed_path}', flush=True)
            report_progress(session, runtime)
    if not worker['pending'] and not worker['errors']:
        print(f'  {tree.name} 文件审查完成', flush=True)


def report_progress(session, runtime, *, workers=False):
    reviewed = sum(len(worker['done']) for worker in session['workers'])
    skipped = sum(len(worker.get('skipped', [])) for worker in session['workers'])
    total = reviewed + skipped + sum(len(worker['pending']) for worker in session['workers'])
    modified = set().union(*(set(worker['approved']) for worker in session['workers']))
    percentage = (reviewed + skipped) / total * 100 if total else 100.0
    lines = [f'审查目录：{session["repo"]}；运行目录：{runtime}',
             f'进度：{reviewed + skipped}/{total}（{percentage:.1f}%）；'
             f'当前有效已审查 {reviewed}；跳过 {skipped}；'
             f'历史累计改动路径 {len(modified)}（含续跑前记录，非当前净差异）']
    current_analysis = session.get('integration_analysis')
    if current_analysis is not None:
        errors = len(_error_paths(current_analysis))
        semantic = sum(len(worker.get('findings', {})) for worker in
                       session.get('repair_coordinator', {}).get('current', {}).get('workers', []))
        lines.append(f'当前集成机械错误文件：{errors}；当前轮次语义待处理文件：{semantic}；'
                     f'当前有效语义审查已完成 {reviewed} 个文件（独立记录）')
    else:
        diagnostics = {json.dumps(item, sort_keys=True) for worker in session['workers']
                       for item in worker.get('mechanical_analysis', {}).get('diagnostics', [])}
        if diagnostics:
            lines.append(f'初始机械检查：{len(diagnostics)} 条去重诊断；'
                         f'当前有效语义审查：已完成 {reviewed} 个文件（独立记录）')
    if workers:
        for number, worker in enumerate(session['workers'], 1):
            current = worker['pending'][0] if worker['pending'] else '无'
            lines.append(f'  worker-{number}  当前有效已审查 {len(worker["done"])}；'
                         f'跳过 {len(worker.get("skipped", []))}；待处理 {current}；'
                         f'工作目录 {worker["tree"]}')
            if worker.get('session_changed_paths'):
                lines.append('    最近会话改动：')
                lines.extend(f'      {path}' for path in worker['session_changed_paths'])
    print('\n'.join(lines), flush=True)


def report_worktrees(session, runtime):
    print(f'\n工作树\n  运行目录：{runtime}\n'
          f'  集成 worktree：{session["integration"]}\n  worker 工作树：', flush=True)
    for number, worker in enumerate(session['workers'], 1):
        print(f'    worker-{number} worktree：{worker["tree"]}\n'
              f'    worker-{number} 日志目录：{runtime / "logs" / f"worker-{number}" / "v3"}', flush=True)


def _integration_stamp(session) -> str:
    values = [session.get('selection_mode', 'all'),
              *[fingerprint(Path(worker['tree']), worker['approved']) for worker in session['workers']]]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _checked_inputs(tree, paths):
    selected = set(paths)
    raw = git(tree, 'ls-files', '--cached', '--others', '--exclude-standard', '-z')
    for item in raw.split(b'\0'):
        if not item:
            continue
        relative = safe_path(os.fsdecode(item))
        if Path(relative).name == 'Cargo.toml':
            selected.add(relative)
            selected.add((Path(relative).parent / 'Cargo.lock').as_posix())
    selected.update({'.infra/bin/align-ci.sh', '.infra/bootstrap.sh', '.infra/tools/defaults.toml',
                     'rust-toolchain', 'rust-toolchain.toml', 'rustfmt.toml', '.rustfmt.toml',
                     '.infra/style/rustfmt.toml', '.infra/style/exceptions.toml',
                     '.cargo/config', '.cargo/config.toml'})
    style_directory = tree / '.infra/style'
    if style_directory.is_symlink():
        raise ValueError('风格验证配置目录不能是符号链接')
    if style_directory.is_dir():
        for source in style_directory.rglob('*'):
            relative = source.relative_to(tree).as_posix()
            if not {'bin', 'target'} & set(source.relative_to(style_directory).parts):
                if source.is_file() or source.is_symlink():
                    selected.add(relative)
    return fingerprint(tree, selected)


def _review_scope(session, tree):
    paths = set(session.get('repair_paths', []))
    for worker in session['workers']:
        paths.update(worker['pending'])
        paths.update(worker['done'])
        paths.update(worker.get('approved', []))
    paths.update(_selection_sources(session, tree))
    return sorted(path for path in paths if path.endswith('.rs') and (tree / path).is_file())


def _round_signature(tree, report, selected, semantic):
    diagnostics = sorted((json.dumps(item, sort_keys=True) for item in report['diagnostics']
                          if item.get('severity') == 'error'))
    values = [diagnostics, fingerprint(tree, selected), semantic]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _round_base_seal(tree):
    paths = _project_paths(tree)
    return {path: [digest, (tree / path).stat().st_mode]
            for path, digest in fingerprint(tree, paths).items()}


def _verify_round_base(current):
    if current.get('base_seal') != _round_base_seal(Path(current['base_tree'])):
        raise RuntimeError('机械修复轮次基线内容已变化；保留现场，拒绝合并')


def _round_workers(session, runtime, tree, targets, semantic, state, *, signature=None):
    """Persist an immutable baseline and isolated workers seeded with the latest diff."""
    number = state['rounds'] + 1
    base = runtime / f'round-base-{number}'
    # A failed setup keeps its artifacts; never reseed an existing worker.
    while base.exists():
        number += 1
        base = runtime / f'round-base-{number}'
    git(Path(session['repo']), 'worktree', 'add', '--detach', str(base), session['head'])
    _seed(tree, base)
    parallel = max(1, session.get('parallel', len(session['workers']) or 1))
    groups = [sorted(targets)[index::min(parallel, len(targets))]
              for index in range(min(parallel, len(targets)))]
    workers = []
    next_number = 1
    for group in groups:
        while (runtime / f'worker-{next_number}').exists():
            next_number += 1
        worker_tree = runtime / f'worker-{next_number}'
        git(Path(session['repo']), 'worktree', 'add', '--detach', str(worker_tree), session['head'])
        _seed(base, worker_tree)
        workers.append({'tree': str(worker_tree), 'pending': group, 'done': [],
                        'approved': [], 'inputs': {}, 'errors': {},
                        'findings': {path: semantic[path] for path in group if semantic.get(path)}})
    current = {'number': number, 'base_tree': str(base), 'base_seal': _round_base_seal(base), 'workers': workers,
               'phase': 'reviewing', 'next_worker': 0}
    state['rounds'] += 1
    state['current'] = current
    if signature is not None:
        current['signature'] = signature
        state['seen'].append(signature)
    save_session(runtime, session)
    return current


def _run_repair_round(session, runtime, integration, state, *, model, env):
    current = state['current']
    _verify_round_base(current)
    workers = current['workers']
    lock = threading.Lock()
    if current['phase'] == 'reviewing':
        for worker in workers:
            if worker['pending']:
                _check_review_context(Path(worker['tree']))
        with ThreadPoolExecutor(max_workers=len(workers)) as executor:
            futures = [executor.submit(_worker, session, worker, runtime, lock, model, env, 'fix')
                       for worker in workers if worker['pending']]
            for future in futures:
                future.result()
        if any(worker['pending'] or worker['errors'] for worker in workers):
            blockers = []
            for worker in workers:
                for path, error in worker['errors'].items():
                    blockers.append(f'{Path(worker["tree"]).name}：{path}：{_short_blocker(error)}')
                if worker['pending'] and not worker['errors']:
                    blockers.append(f'{Path(worker["tree"]).name}：待处理 {worker["pending"]}')
            state['blocked'] = '；'.join(blockers)
            save_session(runtime, session)
            raise RuntimeError('机械修复轮次未收敛；具体阻塞：' + state['blocked']
                               + '；调用预算与 worker 现场已保留供 resume')
        current['phase'] = 'merging'
        save_session(runtime, session)
    related = set().union(*(set(worker['approved']) for worker in workers))
    for index in range(current['next_worker'], len(workers)):
        _verify_round_base(current)
        worker = workers[index]
        result = merge_into_tree(integration, Path(worker['tree']), session['head'],
            runtime / 'round-merges' / f"round-{current['number']}-worker-{index + 1}",
            set(current.get('remaining_paths', worker['approved'])),
            run_codex=run_codex, model=model, env=env,
            base_tree=Path(current['base_tree']), defer_context_findings=True,
            related_paths=related)
        current['merge_result'] = result
        if result['conflict_paths']:
            current['remaining_paths'] = result['conflict_paths']
            save_session(runtime, session)
            raise RuntimeError('机械修复轮次合并有冲突；保留轮次基线与冲突现场供 resume')
        session['repair_paths'] = sorted(set(session.get('repair_paths', [])) | set(worker['approved']))
        current['next_worker'] = index + 1
        current.pop('remaining_paths', None)
        save_session(runtime, session)
    previous = session.get('integration_review_worker', {})
    resolved = set().union(*(set(worker['done']) for worker in workers))
    for path in resolved:
        previous.get('findings', {}).pop(path, None)
        previous.get('errors', {}).pop(path, None)
    if previous:
        previous['pending'] = [path for path in previous.get('pending', []) if path not in resolved]
    state.setdefault('completed', []).append(current)
    state.pop('current', None)
    save_session(runtime, session)


def _integration_review(session, runtime, tree, *, model=None, env=None, changed=(),
                        dependency_context=None):
    """Converge only actual Analyzer errors and explicitly unresolved semantic tasks."""
    state = session.setdefault('repair_coordinator', {'version': 1, 'rounds': 0,
                                                     'seen': [], 'completed': []})
    if state.get('current'):
        _run_repair_round(session, runtime, tree, state, model=model, env=env)
    # Migrate old integration work without reviving stale context-only pending tasks.
    previous = session.get('integration_review_worker', {})
    semantic = {path: findings for path, findings in previous.get('findings', {}).items() if findings}
    if previous:
        previous['pending'] = [path for path in previous.get('pending', []) if path in semantic]
        previous['errors'] = {path: error for path, error in previous.get('errors', {}).items()
                              if path in semantic}
        session['repair_paths'] = sorted(set(session.get('repair_paths', []))
                                         | set(previous.get('approved', [])))
    while True:
        selected = _review_scope(session, tree)
        report = mechanical.analyze(tree, selected, runtime / 'analysis' / tree.name, env=env)
        session['integration_analysis'] = report
        save_session(runtime, session)
        _require_complete_analysis(report)
        if any(path not in selected or not (tree / path).is_file() for path in semantic):
            raise RuntimeError('未解决语义任务的源文件不在可验证范围；保留现场')
        targets = _error_paths(report) | set(semantic)
        targets = {path for path in targets if path in selected and (tree / path).is_file()}
        if _selection(session):
            session['hit_history'] = sorted(set(session.get('hit_history', [])) | _error_paths(report))
        if not targets:
            if semantic:
                raise RuntimeError('未解决语义任务的源文件不在可验证范围；保留现场')
            session.pop('alignment_review_baseline', None)
            save_session(runtime, session)
            return
        signature = _round_signature(tree, report, selected, semantic)
        if signature in state['seen']:
            state['blocked'] = 'Analyzer 诊断与相关源码状态重复，机械修复无进展'
            save_session(runtime, session)
            raise RuntimeError(state['blocked'])
        if state['rounds'] >= 16:
            state['blocked'] = '机械修复超过全局 16 轮上限，保留现场'
            save_session(runtime, session)
            raise RuntimeError(state['blocked'])
        current = _round_workers(session, runtime, tree, targets, semantic, state, signature=signature)
        print(f"集成后机械修复：第 {state['rounds']} 轮，{len(targets)} 个文件，"
              f"{len(current['workers'])} 个并行 worker", flush=True)
        _run_repair_round(session, runtime, tree, state, model=model, env=env)
        semantic = {}
        if previous:
            previous['findings'] = {}
            previous['pending'] = []
            previous['errors'] = {}


def _settle_integrated_style(session, integration, runtime, paths, *, model, env,
                             skip_alignment, prepare_environment, dependency_repairs):
    for attempt in range(16):
        dependencies_before = prepare_environment() if prepare_environment else None
        integration = integration.resolve(strict=True)
        _integration_review(session, runtime, integration, model=model, env=env,
                            dependency_context=dependencies_before)
        before = fingerprint(integration, _project_paths(integration) if _selection(session)
                             else rust_files(integration))
        configs_before = _checked_inputs(integration, [])
        session['alignment_review_baseline'] = {
            'tree': str(integration), 'sources': before, 'configs': configs_before}
        save_session(runtime, session)
        report = finalize_style(integration, runtime, paths | _changes(session, integration),
            run_codex=run_codex, model=model, env=env, alignment=not skip_alignment,
            prepare_environment=prepare_environment, dependency_repairs=dependency_repairs,
            **({'repository_scope': True} if _selection(session) else {}))
        if not report['ok']:
            return report
        current = (_project_paths(integration) if _selection(session)
                   else set(rust_files(integration)))
        after = fingerprint(integration, set(before) | set(current))
        changed = {path for path in after if before.get(path) != after.get(path)}
        if configs_before != _checked_inputs(integration, []):
            changed.update(current)
        session['repair_paths'] = sorted(set(session.get('repair_paths', []))
            | changed | set(report.get('dependency_paths', [])))
        configs_after_alignment = _checked_inputs(integration, [])
        dependencies_after = prepare_environment() if prepare_environment else None
        integration = integration.resolve(strict=True)
        _integration_review(session, runtime, integration, model=model, env=env, changed=changed,
                            dependency_context=dependencies_after)
        # Reviewer edits need fresh alignment/syntax verification, not just an old stamp.
        if (after == fingerprint(integration, set(after) | (_project_paths(integration) if _selection(session)
                                                              else set(rust_files(integration))))
                and configs_after_alignment == _checked_inputs(integration, [])):
            return report
        paths |= _changes(session, integration) | set(session.get('repair_paths', []))
        print(f'机械修复修改了源码，重新验收（{attempt + 1}）', flush=True)
    return {'ok': False, 'unresolved': ['alignment 与机械修复在全局轮次上限内未收敛']}


def _short_blocker(error: str, limit: int = 180) -> str:
    """Keep terminal failures actionable; full diagnostics remain in session/log files."""
    prefix = '确定性分析未完成：'
    if error.startswith(prefix):
        try:
            diagnostics = json.loads(error[len(prefix):])
        except (json.JSONDecodeError, TypeError):
            diagnostics = None
        if isinstance(diagnostics, list):
            config_errors = [item.get('reason', '') for item in diagnostics
                             if isinstance(item, dict) and item.get('path') == ''
                             and item.get('reason')]
            affected = sorted({item.get('path') for item in diagnostics
                               if isinstance(item, dict) and item.get('path')})
            if config_errors:
                detail = config_errors[0]
                if len(affected):
                    detail += f'；另有 {len(affected)} 个文件的诊断因分析未完成而阻塞'
                return detail[:limit] + ('…' if len(detail) > limit else '')
            return f'分析未完成，{len(affected)} 个文件受影响；完整诊断保存在运行日志中'

    match = re.search(r'跨文件改动缺少读取记录：(.+)', error)
    if match:
        paths = [path.strip() for path in match.group(1).split(',') if path.strip()]
        examples = '、'.join(paths[:3])
        suffix = f' 等 {len(paths)} 个路径' if len(paths) > 3 else ''
        return f'报告引用了 {len(paths)} 个未记录读取的跨文件改动（如 {examples}{suffix}）；详见任务日志'

    return error if len(error) <= limit else error[:limit].rstrip() + '…（详见任务日志）'


def _execute_session(session, runtime, *, model=None, env=None, mode='fix', skip_alignment=False) -> int:
    lock = threading.Lock()
    save_session(runtime, session)
    _check_codex_sandbox(runtime, Path(session['repo']), env)
    for worker in session['workers']:
        if worker['pending']:
            _check_review_context(Path(worker['tree']))
    report_progress(session, runtime, workers=True)
    if session['workers']:
        session['phase'] = 'reviewing'
        with ThreadPoolExecutor(max_workers=len(session['workers'])) as executor:
            futures = [executor.submit(_worker, session, worker, runtime, lock, model, env, mode)
                       for worker in session['workers']]
            pending = set(futures)
            while pending:
                done, pending = wait(pending, timeout=15, return_when=FIRST_COMPLETED)
                if not done:
                    with lock:
                        report_progress(session, runtime, workers=True)
                for future in done:
                    future.result()
    if any(worker['pending'] or worker['errors'] for worker in session['workers']):
        session['phase'] = 'incomplete'
        save_session(runtime, session)
        print(f'审查未完成，停止后续合并（退出码 1）；运行目录：{runtime}', flush=True)
        for worker in session['workers']:
            name = Path(worker['tree']).name
            for path, error in worker['errors'].items():
                print(f'  {name} 阻塞：{path}；原因：{_short_blocker(error)}', flush=True)
            if worker['pending']:
                print(f'  {name} 剩余 {len(worker["pending"])} 个任务', flush=True)
        print(f'任务与现场已保留；可 resume：{runtime}', flush=True)
        return 1
    if mode == 'review':
        has_findings = any(worker['findings'] for worker in session['workers'])
        session['phase'] = 'partial' if has_findings else 'completed'
        save_session(runtime, session)
        return int(has_findings)
    stamp = _integration_stamp(session)
    integration = Path(session['integration'])
    if session.get('integrated_fingerprint') != stamp:
        progress = session.get('integration_progress', {})
        if progress.get('fingerprint') != stamp or progress.get('tree') != str(integration):
            # Worker inputs changed: retain the old stage, start from the immutable seed.
            number = 1
            while (runtime / f'integration-v3-{number}').exists():
                number += 1
            integration = runtime / f'integration-v3-{number}'
            git(Path(session['repo']), 'worktree', 'add', '--detach', str(integration), session['head'])
            _seed(Path(session.get('seed_integration', session['integration'])), integration)
            session['integration'] = str(integration)
            progress = {'fingerprint': stamp, 'tree': str(integration), 'next_worker': 0}
            session['integration_progress'] = progress
            session['repair_paths'] = []
            session.pop('checked_fingerprint', None)
        session['phase'] = 'integrating'
        save_session(runtime, session)
        print(f'集成 worker 改动：{integration}', flush=True)
        for index in range(progress['next_worker'], len(session['workers'])):
            worker = session['workers'][index]
            number = index + 1
            remaining = set(progress.get('remaining_paths', worker['approved']))
            print(f'  合并 worker-{number}；Rust 路径 {len(remaining)} 个；'
                  f'工作目录：{worker["tree"]}', flush=True)
            result = merge_into_tree(integration, Path(worker['tree']), session['head'],
                runtime / 'integration-merges' / f'{integration.name}-worker-{number}',
                remaining, run_codex=run_codex, model=model, env=env,
                base_tree=_dirty_seed(session, integration),
                defer_context_findings=True,
                related_paths=set().union(*(set(item['approved']) for item in session['workers'])))
            for finding in result.get('context_findings', []):
                print(f'  集成诊断交由全项目 alignment 处理：{finding}', flush=True)
            session.setdefault('integration_findings', []).extend(result.get('context_findings', []))
            if result['conflict_paths']:
                progress['remaining_paths'] = result['conflict_paths']
                session['phase'] = 'conflicts'
                session['merge_result'] = result
                save_session(runtime, session)
                print(f'worker 合并仍有冲突：{result["conflict_paths"]}；现场：{result["artifacts"]}', flush=True)
                return 1
            progress['next_worker'] = index + 1
            progress.pop('remaining_paths', None)
            save_session(runtime, session)
        session['integrated_fingerprint'] = stamp
        session.pop('checked_fingerprint', None)
        session['repair_paths'] = []
        save_session(runtime, session)
    paths = _changes(session, integration) | set(session.get('repair_paths', []))
    session['phase'] = 'preparing-dependencies'
    save_session(runtime, session)
    dependency_repairs = DependencyRepairs(Path(session['repo']), integration, runtime)
    prepare_environment = dependency_repairs.prepare
    dependency_environment = prepare_environment()
    # Dependency preparation may move the managed worktree and leave its entry
    # as an alias. Keep the journaled session entry, but scan the physical tree.
    integration = integration.resolve(strict=True)
    dependency_errors = dependency_repairs.validate()
    if dependency_errors:
        session['phase'] = 'incomplete'
        session['dependency_errors'] = dependency_errors
        save_session(runtime, session)
        print(f'本地依赖修复范围检查失败：{dependency_errors}', flush=True)
        return 1
    _integration_review(session, runtime, integration, model=model, env=env,
                        dependency_context=dependency_environment)
    paths |= _changes(session, integration) | set(session.get('repair_paths', []))
    checked = _checked_inputs(integration, paths)
    checked['<repair-algorithm>'] = 'coordinator-rounds-v1'
    checked['<selection-mode>'] = session.get('selection_mode', 'all')
    if dependency_environment:
        checked['<local-dependency-snapshots>'] = dependency_environment
    if (session.get('checked_fingerprint') != checked
            or session.get('checked_alignment_skipped', False) != skip_alignment):
        session['phase'] = 'syntax' if skip_alignment else 'alignment'
        save_session(runtime, session)
        install_inputs(integration)
        if skip_alignment:
            print('按显式 --skip-alignment 跳过 alignment；继续语法检查及原工作区合并。', flush=True)
        label = '编译器纯语法检查（alignment 已跳过）' if skip_alignment else '全项目 alignment 与编译器纯语法检查'
        print(f'{label}：{integration}\n'
              f'  日志目录：{runtime / "logs/final-style"}', flush=True)
        report = _settle_integrated_style(session, integration, runtime, paths, model=model, env=env,
                                skip_alignment=skip_alignment,
                                prepare_environment=prepare_environment, dependency_repairs=dependency_repairs)
        report['alignment_skipped'] = skip_alignment
        session['final_style'] = report
        session['repair_paths'] = sorted(set(session.get('repair_paths', []))
                                         | set(report.get('dependency_paths', [])))
        if not report['ok']:
            session['phase'] = 'incomplete'
            save_session(runtime, session)
            failed_check = '语法检查未完成（alignment 已显式跳过）' if skip_alignment else 'alignment 或语法检查未完成'
            print(f'{failed_check}；日志：{runtime / "logs/final-style"}', flush=True)
            return 1
        session['local_dependency_repairs'] = dependency_repairs.changes()
        session['dependency_syntax_results'] = {}
        for repair in session['local_dependency_repairs']:
            dependency_tree = Path(repair['tree'])
            print(f'本地依赖编译器纯语法检查：{dependency_tree}', flush=True)
            dependency_report = finalize_style(dependency_tree, runtime / 'dependency-checks' / dependency_tree.name,
                repair['paths'], run_codex=run_codex, model=model, env=env, alignment=False, allow_repair=False)
            session['dependency_syntax_results'][repair['tree']] = dependency_report
            if not dependency_report['ok']:
                session['phase'] = 'incomplete'
                save_session(runtime, session)
                print(f'本地依赖语法检查未完成：{dependency_tree}；现场及修复已保留', flush=True)
                return 1
        paths = _changes(session, integration) | set(session.get('repair_paths', []))
        session['checked_fingerprint'] = _checked_inputs(integration, paths)
        session['checked_fingerprint']['<repair-algorithm>'] = 'coordinator-rounds-v1'
        session['checked_fingerprint']['<selection-mode>'] = session.get('selection_mode', 'all')
        dependency_environment = prepare_environment()
        if dependency_environment:
            session['checked_fingerprint']['<local-dependency-snapshots>'] = dependency_environment
        session['checked_alignment_skipped'] = skip_alignment
        save_session(runtime, session)
    session['local_dependency_repairs'] = dependency_repairs.changes()
    session['phase'] = 'merging'
    save_session(runtime, session)
    dependency_conflicts = False
    for repair in session['local_dependency_repairs']:
        dependency_tree = Path(repair['tree'])
        print(f'合并本地依赖修复：{dependency_tree} → {repair["source"]}；路径 {len(repair["paths"])} 个', flush=True)
        dependency_result = write_back(Path(repair['source']), dependency_tree, None,
            runtime / 'dependency-writebacks' / dependency_tree.name, repair['paths'],
            run_codex=run_codex, model=model, env=env, base_tree=Path(repair['base_tree']),
            validate=lambda merged, planned: finalize_style(
                merged, Path(merged).parent, planned, run_codex=run_codex,
                model=model, env=env, alignment=False, allow_repair=False))
        session.setdefault('dependency_merge_results', {})[repair['tree']] = dependency_result
        save_session(runtime, session)
        if dependency_result['conflict_paths']:
            dependency_conflicts = True
            print(f'请手动解决依赖回写冲突：{repair["source"]}：{dependency_result["conflict_paths"]}；'
                  f'现场：{dependency_result["artifacts"]}', flush=True)
    if dependency_conflicts:
        session['phase'] = 'conflicts'
        save_session(runtime, session)
        print('本地依赖尚有未解决冲突，保留当前项目集成树，停止项目回写。', flush=True)
        return 1
    print(f'合并到原始工作树：{session["repo"]}；Rust 路径 {len(rust_changes(integration))} 个；'
          f'必要依赖文件 {len(set(session.get("repair_paths", [])))} 个\n'
          f'  合并现场目录：{runtime / "writeback-v3"}', flush=True)
    result = write_back(Path(session['repo']), integration, session['head'], runtime / 'writeback-v3',
                        paths, run_codex=run_codex, model=model, env=env,
                        base_tree=_dirty_seed(session, integration),
                        validate=lambda merged, planned: finalize_style(
                            merged, Path(merged).parent, planned, run_codex=run_codex,
                            model=model, env=env, alignment=False, allow_repair=False,
                            **({'repository_scope': True} if _selection(session) else {})))
    session['merge_result'] = result
    has_findings = any(worker['findings'] for worker in session['workers'])
    session['phase'] = 'conflicts' if result['conflict_paths'] else ('partial' if has_findings else 'completed')
    save_session(runtime, session)
    print(f'风格修正合并：{len(result["applied_paths"])} 个路径；运行目录：{runtime}', flush=True)
    if result['conflict_paths']:
        print(f'请手动解决保留的冲突：{result["conflict_paths"]}；现场：{result["artifacts"]}', flush=True)
    if has_findings:
        print('仍有未解决的风格项，详见 session-v3.json 的 findings。', flush=True)
    return int(bool(result['conflict_paths']) or has_findings)


def execute_session(session, runtime, *, model=None, env=None, mode='fix', skip_alignment=False) -> int:
    """Give every unexpected stage failure a durable, actionable explanation."""
    session.pop('last_failure', None)
    try:
        env = mechanical.prepare_project(Path(session['repo']), runtime, env=env)
        return _execute_session(session, runtime, model=model, env=env, mode=mode,
                                skip_alignment=skip_alignment)
    except Exception as error:
        runtime = Path(runtime)
        failure = {'phase': session.get('phase', 'unknown'), 'type': type(error).__name__,
                   'reason': str(error) or repr(error), 'runtime': str(runtime),
                   'integration': session.get('integration'), 'traceback': traceback.format_exc()}
        try:
            directory = runtime / 'logs' / 'failures'
            directory.mkdir(parents=True, exist_ok=True)
            number = 1
            while True:
                log = directory / f'failure-{number:04d}.json'
                try:
                    with log.open('x') as output:
                        failure['log'] = str(log)
                        json.dump(failure, output, ensure_ascii=False, indent=2)
                    break
                except FileExistsError:
                    number += 1
            session['last_failure'] = failure
            session['phase'] = 'incomplete'
            save_session(runtime, session)
        except Exception as save_error:
            print(f'失败记录无法完整保存：{save_error}', flush=True)
        print(f'审查未完成（退出码 1）；失败阶段：{failure["phase"]}；'
              f'原因：{failure["type"]}: {failure["reason"]}', flush=True)
        print(f'  失败日志：{failure.get("log", "未能写入")}\n'
              f'  已完成任务和工作树保留；可恢复：rust-style-review.sh --resume {runtime}', flush=True)
        return 1


def main(argv=None) -> int:
    global ACTIVE_RUNTIME
    parser = argparse.ArgumentParser(description='审阅并修正 Rust 风格，可恢复任务进度')
    parser.add_argument('paths', nargs='*')
    parser.add_argument('--repo')
    parser.add_argument('--resume', type=Path)
    parser.add_argument('--retry-blocked', metavar='REASON',
                        help='仅 resume：为风格阻塞任务追加一批有限额度，记录已修正根因；相同原因幂等')
    parser.add_argument('--skip-alignment', action='store_true',
                        help='显式跳过本次 alignment，保留语法检查并合并到原工作区')
    parser.add_argument('--parallel', type=int, default=5)
    parser.add_argument('--mode', choices=['fix', 'review'])
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--fix', action='store_true',
                        help='先用 Analyzer 扫描，仅对 error 命中文件执行完整语义审查与修正')
    parser.add_argument('--worktree', action='store_true', help='兼容参数；修正始终在隔离树执行')
    parser.add_argument('--model', '-m', default='gpt-6-luna',
                        help='审查模型（默认：gpt-6-luna）')
    parser.add_argument('--proxy', action='store_true', default=None,
                        help='使用 Cursor CLI 代理配置（默认继承当前进程环境）')
    parser.add_argument('--no-proxy', dest='proxy', action='store_false',
                        help='清除传给审查进程的 HTTP、HTTPS 和 ALL 代理环境变量')
    parser.add_argument('--debug', action='store_true')
    args = parser.parse_args(argv)
    try:
        config.max_retries()
    except ValueError as error:
        parser.error(str(error))
    if args.fix and args.mode == 'review':
        parser.error('--fix 仅支持 --mode fix')
    if args.parallel < 1:
        parser.error('--parallel 必须为正数')
    if args.repo and args.paths or args.resume and (args.paths or args.repo or args.dry_run):
        parser.error('仓库路径与 resume 参数不能混用')
    if args.retry_blocked is not None and (not args.resume or not args.retry_blocked.strip()):
        parser.error('--retry-blocked 需要 --resume 和非空恢复原因')
    print(f'审查模型：{args.model}', flush=True)
    standard_source.prepare(args.resume)
    env = proxy_environment(args.proxy)
    if args.resume:
        runtime = args.resume.resolve()
        ACTIVE_RUNTIME = runtime
        session = load_session(runtime)
        saved_mode = session.get('mode', 'fix')
        if args.mode is not None and args.mode != saved_mode:
            parser.error('resume 不能改变原运行的 review/fix 模式')
        if args.fix and not _selection(session):
            parser.error('resume 不能将普通运行切换为 --fix 筛选模式')
        if _selection(session) and saved_mode != 'fix':
            parser.error('--fix 运行必须使用 fix 模式')
        _resume_blocked_tasks(session, runtime, args.retry_blocked)
        print(f'恢复运行：{runtime}\n  原仓库：{session["repo"]}', flush=True)
        report_worktrees(session, runtime)
        needs_alignment = session.get('checked_alignment_skipped', False) and not args.skip_alignment
        if session['phase'] == 'completed' and needs_alignment:
            session['phase'] = 'alignment'
            print('上次显式跳过了 alignment；本次未指定跳过，将补做完整检查。', flush=True)
        return execute_session(session, runtime, model=args.model, env=env, mode=saved_mode,
                               skip_alignment=args.skip_alignment)
    default_root = os.environ.get('RUST_STYLE_REVIEW_DEFAULT_ROOT') or os.getcwd()
    scopes = [Path(value).resolve() for value in (args.paths or [args.repo or default_root])]
    first = scopes[0].parent if scopes[0].is_file() else scopes[0]
    repo = Path(os.fsdecode(git(first, 'rev-parse', '--show-toplevel')).strip()).resolve()
    if any(scope != repo and repo not in scope.parents for scope in scopes):
        parser.error('所有路径必须属于同一仓库')
    paths = _files(repo, scopes)
    scan_paths = list(paths)
    initial_report = None
    runtime = None
    if args.fix:
        runtime = Path(tempfile.mkdtemp(prefix='rust-review.')).resolve()
        ACTIVE_RUNTIME = runtime
        if not args.dry_run:
            env = mechanical.prepare_project(repo, runtime, env=env)
            paths = _files(repo, scopes)
            scan_paths = list(paths)
        initial_report = mechanical.analyze(repo, paths, runtime / 'analysis' / 'initial', env=env)
        _require_complete_analysis(initial_report)
        paths = sorted(set(paths) & _error_paths(initial_report))
        print(f'Analyzer 扫描范围：{len(scan_paths)} 个文件；完整语义审查命中：{len(paths)} 个文件。'
              '未命中文件未做语义审查。', flush=True)
    worker_count = min(args.parallel, len(paths))
    print(f'审查目标\n  原仓库：{repo}\n  待审文件：{len(paths)}\n  worker：{worker_count}', flush=True)
    if args.dry_run:
        for index in range(worker_count):
            group = paths[index::worker_count]
            print(f'worker-{index + 1}：{len(group)} 个文件\n'
                  + '\n'.join(f'  {path}' for path in group), flush=True)
        return 0
    if not paths:
        if args.fix:
            print('Analyzer 没有 error 命中；无需 agent 或 alignment。', flush=True)
            return 0
        raise ValueError('没有可审阅的 Rust 文件')
    runtime = runtime or Path(tempfile.mkdtemp(prefix='rust-review.')).resolve()
    ACTIVE_RUNTIME = runtime
    print(f'运行目录：{runtime}', flush=True)
    if not args.fix:
        env = mechanical.prepare_project(repo, runtime, env=env)
    # The authorized updater can refresh managed files before the seed snapshot.
    if not args.fix:
        paths = _files(repo, scopes)
    if not paths:
        raise ValueError('基础设施更新后没有可审阅的 Rust 文件')
    session = new_session(repo, paths, runtime, args.parallel)
    standard_source.prepare(runtime, announce=False)
    session['mode'] = args.mode or 'fix'
    session['selection_mode'] = 'analyzer_errors' if args.fix else 'all'
    session.update(initial_scan_paths=scan_paths,
                   requested_scopes=[scope.relative_to(repo).as_posix() for scope in scopes])
    if args.fix:
        session.update(initial_scan_paths=scan_paths,
                       requested_scopes=[scope.relative_to(repo).as_posix() for scope in scopes],
                       hit_history=list(paths), initial_mechanical_analysis=initial_report)
    session['rules_source'] = standard_source.provenance()
    report_worktrees(session, runtime)
    return execute_session(session, runtime, model=args.model, env=env, mode=session['mode'],
                           skip_alignment=args.skip_alignment)


def _print_final_result(code, argv, reason):
    """Keep the process outcome as the final line, after all usage reporting."""
    session = {}
    if ACTIVE_RUNTIME is not None:
        try:
            stored = json.loads((Path(ACTIVE_RUNTIME) / SESSION).read_text())
            if isinstance(stored, dict):
                session = stored
        except (OSError, ValueError):
            pass
    options = argv[:argv.index('--')] if '--' in argv else argv
    if code == 130:
        status, detail = '已中断', '用户中断；任务现场保留'
    elif code:
        status = '失败'
        detail = reason
        if not detail:
            detail = {'conflicts': '存在未解决的合并冲突',
                      'partial': '仍有未解决的风格项'}.get(session.get('phase'), '审查未完成')
            errors = [str(error) for worker in session.get('workers', [])
                      for error in worker.get('errors', {}).values()]
            failure = session.get('last_failure', {})
            if isinstance(failure, dict) and failure.get('reason'):
                detail += '；' + str(failure['reason'])
            elif errors:
                detail += '；' + _short_blocker(errors[0])
    else:
        status = '成功'
        if '--help' in options or '-h' in options:
            detail = '帮助信息已显示'
        elif '--dry-run' in options:
            detail = '预演完成，未执行审查或回写'
        elif session.get('mode') == 'review':
            detail = '只读审查完成'
        elif session.get('phase') == 'completed':
            detail = '审查与合并完成'
            merge = session.get('merge_result', {})
            if isinstance(merge.get('applied_paths'), list):
                detail += f'；本次新增回写 {len(merge["applied_paths"])} 个路径'
            if session.get('checked_alignment_skipped'):
                detail += '；按参数跳过 alignment'
        elif '--fix' in options and not session:
            detail = '机械扫描完成，没有 error 命中；未执行语义审查'
        else:
            detail = '操作已完成'
    detail = _short_blocker(' '.join(str(detail).split()))
    if ACTIVE_RUNTIME is not None:
        print(f'运行目录：{ACTIVE_RUNTIME}', flush=True)
    print(f'最终结果：{status}（退出码 {code}）；{detail}', flush=True)


def run_cli(argv=None, *, report_usage=None):
    """Share outcome, exception and exit-code handling between both CLI entries."""
    global ACTIVE_RUNTIME
    ACTIVE_RUNTIME = None
    argv = list(sys.argv[1:] if argv is None else argv)
    code, reason = 1, None
    try:
        code = int(main(argv) or 0)
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else (0 if error.code is None else 1)
        if code:
            reason = '参数或命令行处理失败' if isinstance(error.code, int) else str(error.code)
    except KeyboardInterrupt:
        code = 130
    except Exception as error:
        reason = f'{type(error).__name__}: {error}'
        if not isinstance(error, (OSError, RuntimeError, ValueError)):
            traceback.print_exc()
        print(f'风格审查未完成：{reason}', file=sys.stderr, flush=True)
    finally:
        if report_usage is not None:
            try:
                report_usage()
            except KeyboardInterrupt:
                code = 130
            except Exception as error:
                print(f'token 统计失败：{error}', file=sys.stderr, flush=True)
        try:
            _print_final_result(code, argv, reason)
        except Exception as error:
            print(f'最终状态明细无法读取：{error}', file=sys.stderr, flush=True)
            status = '已中断' if code == 130 else ('失败' if code else '成功')
            print(f'最终结果：{status}（退出码 {code}）；明细见上方日志', flush=True)
    return code


if __name__ == '__main__':
    sys.exit(run_cli())

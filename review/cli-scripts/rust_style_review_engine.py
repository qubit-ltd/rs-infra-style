"""One style-review task; no build, dependency resolution, or project repair."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import copy
import time
import difflib

import rust_style_review_state as state
import rust_style_review_config as config
from rust_style_review_contract import (AgentExecutionError, COPYRIGHT_CONFIGS, INLINE_TEST_RULES,
                                        pending_inline_test_moves, project_context,
                                        workspace_routing_timed_out)
from rust_style_review_merge import git, regular_destination, safe_path
from rust_style_review_context import INDEX, compatible_index_change, install_dependency_context
from rust_style_review_standard import RULES
import rust_style_review_standard as standard_source

SCRIPTS = Path(__file__).resolve().parent
SCHEMA = SCRIPTS / 'config/rust-style/review-result.schema.json'
SKILL = SCRIPTS.parent / 'dot-agents/skills/rust-style-review-file/SKILL.md'
EDITING_POLICY = SKILL.parent / 'references/source-editing.md'
REVIEW_PROTOCOL = 6


def diagnostic_token(item):
    return f"[{item['check_id']}@{item['path']}:{item.get('line', 1)}:{item.get('column', 1)}]"


def error_diagnostics(diagnostics):
    return [item for item in diagnostics if item.get('severity') == 'error']


def diagnostic_context(tree, path, diagnostics, logs):
    errors = error_diagnostics(diagnostics)
    if not errors:
        return ''
    previous = {}
    for artifact in sorted(logs.glob('task-*.json'), reverse=True):
        if artifact.name.endswith(('.before.json', '.accepted.json')):
            continue
        try:
            report = json.loads(artifact.read_text())
        except (ValueError, OSError):
            continue
        if report.get('main_file') == path:
            previous = {r['id']: r for r in report.get('rules', [])}
            break
    lines = (tree / path).read_text().splitlines() if (tree / path).is_file() else []
    evidence = []
    for item in errors:
        line = item.get('line', 1)
        evidence.append({'diagnostic': diagnostic_token(item),
                         'symbol': item.get('evidence', ''),
                         'source': [f'{n + 1}: {lines[n]}'
                                    for n in range(max(0, line - 4), min(len(lines), line + 3))],
                         'previous_rule_response': previous.get(item['rule_id'])})
    header_guidance = (
        '\nDOC-001 按文件报告。用 coverage.evidence 核对配置来源和模板。'
        'fix 模式用该文件的 help 中建议的注释块修正文件头，保留已有合法年份及其他源码。'
        '按 help 说明填充剩余年份占位符，随后复读文件顶部。'
        if any(item['rule_id'] == 'DOC-001' for item in errors) else '')
    return ('\n逐条机械诊断验收：以下 error 仍由扫描器报告。' + header_guidance +
            '\n声明类诊断先按 path、line、column 和附近源码确认命中声明，在证据中注明声明种类（如字段、方法、类型）、'
            '所属类型或模块及名称；不得仅凭符号名搜索定位。'
            '例如字段 JsonNumberLengthWriter.len 与方法 JsonNumberLengthWriter::len() 是不同声明，'
            '方法已有 Rustdoc 不能证明字段已有 Rustdoc；同规则下其他声明的文档也不能替代命中声明的文档。'
            '行列属于扫描时快照；若源码已修改导致位置偏移，结合原始位置、声明种类和所属结构重新定位，'
            '必要时读取更多上下文，不得仅因位置偏移或同名声明已合规就认定诊断过期。'
            '修复后实际复读被诊断声明及其文档，确认改动针对该声明。'
            '每条诊断须在对应 rules.evidence 中原样包含 diagnostic 标识，并分别说明已修复、争议或无法处理及依据。'
            '争议必须引用具体规则条文和命中源码；trait 实现不自动豁免。'
            '常见定位陷阱：rustdoc-presence 可能命中私有字段而非同名 getter；'
            'required-documentation-sections 可能命中 Display::fmt 的 formatter 参数；按实际签名补充适用章节。'
            'documentation-attribute-order 中 #[doc(hidden)] 也属于 doc 属性，须与 Rustdoc 一起位于 cfg 等非文档属性之前，'
            '不能只移动 /// 而遗留后面的 doc 属性。'
            'import-groups 中同一模块的 re-export 也参与分组；本地模块可用 self:: 或 super:: 明确路径，'
            '避免把本地模块当作外部 crate 混入外部依赖组；同组导入之间不留空行。'
            '上轮 PASS 不能消除仍存在的机械诊断；无依据不得重复宣称诊断不存在。'
            '误报解释仅记录争议，不能撤销机械验收；无法修复或存在争议时保留 unresolved，不能伪报通过。\n'
            + json.dumps(evidence, ensure_ascii=False))


def validate_diagnostic_responses(result, diagnostics):
    rules = {item['id']: item for item in result.get('rules', [])}
    missing = []
    for item in error_diagnostics(diagnostics):
        evidence = rules.get(item['rule_id'], {}).get('evidence', '')
        token = diagnostic_token(item)
        if token in evidence:
            continue
        # Reports may abbreviate repeated coordinates after a full identifier.
        # Require exactly one established check/path to avoid attributing a
        # response to another file or another subcheck with the same position.
        identity = token[1:].rsplit(':', 2)[0]
        coordinate = f":{item.get('line', 1)}:{item.get('column', 1)}"
        markers = list(re.finditer(r'\[([a-z][a-z0-9-]*@[^\]\n]+?):\d+:\d+\]', evidence))
        if ({marker.group(1) for marker in markers} == {identity}
                and re.search(re.escape(coordinate) + r'(?!\d)', evidence)) or any(marker.group(1) == identity and re.search(
                re.escape(coordinate) + r'(?!\d)',
                (re.match(r'(?:[\s`、,，\[\]]*:\d+:\d+)*', evidence[marker.end():]).group()))
               for marker in markers):
            continue
        missing.append(token)
    if missing:
        raise ValueError('未逐条回应命中符号的机械诊断，请在对应 rules.evidence 中保留标识并解释处理结果：'
                         + '、'.join(missing))


def rule_section(rule_id):
    content = RULES.read_text()
    match = re.search(r'^## ' + rule_id + r'[：:].*?(?=^## |\Z)',
                      content, re.M | re.S)
    return match.group(0).strip() if match else ''


def compatible_rules_digests():
    # Cache compatibility follows this run's pin, not a newly refreshed main.
    return {standard_source.digest()}


def task_schema(path, candidates, output, expected_rules=None, *, org_repair=False):
    schema = json.loads(SCHEMA.read_text())
    schema['properties']['main_file'] = {'type': 'string', 'enum': [path]}
    ids = sorted(state.rule_ids() if expected_rules is None else expected_rules)
    rules = schema['properties']['rules']
    rules['minItems'] = rules['maxItems'] = len(ids)
    rules['items']['properties']['id']['enum'] = ids
    inline = schema['properties']['inline_tests']
    inline['minItems'] = inline['maxItems'] = len(candidates)
    if org_repair:
        fields = ('symbol', 'source', 'owner', 'module_entry', 'status')
        properties = {name: {'type': 'string'} for name in fields}
        properties['status']['enum'] = ['MOVED', 'PENDING']
        schema['properties']['org_targets'] = {
            'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                                      'required': list(fields), 'properties': properties}}
        schema['required'].append('org_targets')
    if candidates:
        alternatives = []
        for candidate in sorted(candidates):
            source, function, line = candidate.rsplit(':', 2)
            item = copy.deepcopy(inline['items'])
            for key, value in (('path', source), ('function', function), ('line', int(line))):
                item['properties'][key] = {'type': 'integer' if key == 'line' else 'string',
                                           'enum': [value]}
            alternatives.append(item)
        inline['items'] = {'anyOf': alternatives}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + '\n')
    return output


def run_codex(command, log_path, prompt, env):
    policy = EDITING_POLICY.read_text()
    if policy not in prompt:
        prompt += '\n\n' + policy
    retries = config.max_retries()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('wb') as output:
        for attempt in range(retries + 1):
            start = output.tell()
            outcome = subprocess.run(command, input=prompt.encode(), stdout=output,
                                     stderr=subprocess.STDOUT, env=env)
            output.flush()
            if outcome.returncode == 0:
                return outcome
            with log_path.open('rb') as recorded:
                recorded.seek(max(start, log_path.stat().st_size - 8192))
                tail = recorded.read().decode(errors='replace').lower()
            overloaded = ('selected model is at capacity' in tail
                          or ('429' in tail and 'too many requests' in tail))
            routing_timeout = workspace_routing_timed_out(tail)
            if not (routing_timeout or overloaded) or attempt == retries:
                return outcome
            reason = 'Codex 工作区路由发现超时' if routing_timeout else '模型容量不足'
            note = f'{reason}；保留当前任务改动和模型，30 秒后重试（{attempt + 1}/{retries}）；日志：{log_path}'
            print(f'    {note}', flush=True)
            output.write(('\n' + note + '\n').encode())
            output.flush()
            time.sleep(30)
            if attempt == 0:
                prompt += ('\n这是临时执行错误后的同一任务重试。保留此前重试已写入的改动；'
                           '它们仍属于原任务起始快照后的累计差异，须一并读取、核对和报告，不能丢弃或仅报告本次新增改动。')


def install_inputs(tree: Path) -> set[str]:
    sources = {
        '.codex/skills/qubit-rust-style-file-review/SKILL.md': SKILL,
        '.codex/skills/qubit-rust-style-file-review/references/source-editing.md': EDITING_POLICY,
    }
    for relative, source in standard_source.sources().items():
        sources['.codex/rust-style-rules/' + relative.as_posix()] = source
    for relative, source in sources.items():
        target = tree / relative
        if target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                      if parent != tree and tree in parent.parents):
            raise ValueError(f'审查输入目标为符号链接：{relative}')
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return set(sources)


def fingerprint(tree: Path, paths) -> dict:
    result = {}
    for relative in sorted(set(paths)):
        path = tree / safe_path(relative)
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents
                                    if parent != tree and tree in parent.parents):
            raise ValueError(f'审查输入不能是符号链接：{relative}')
        result[relative] = ({'digest': hashlib.sha256(path.read_bytes()).hexdigest(),
                             'mode': stat.S_IMODE(path.stat().st_mode)}
                            if path.is_file() else None)
    return result


def crate_root(tree: Path, path: str) -> Path:
    for parent in ((tree / path).parent, *(tree / path).parent.parents):
        if parent != tree and tree not in parent.parents:
            break
        if (parent / 'Cargo.toml').is_file():
            return parent
    return tree


def archive_source_snapshot(logs, data):
    """Retain task inputs by content hash, outside the mutable worker tree."""
    relative = 'source-snapshots/' + hashlib.sha256(data).hexdigest() + '.bin'
    if not regular_destination(logs, relative):
        raise ValueError(f'任务源码快照路径不安全：{relative}')
    target = logs / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.read_bytes() != data:
            raise ValueError(f'任务源码快照内容已变化：{target}')
    else:
        with target.open('xb') as output:
            output.write(data)
        target.chmod(0o444)
    return target


def _archive_task_sources(tree, before, logs, *, repository_scope=False):
    for relative, record in before['paths'].items():
        if (record['kind'] != 'file' or relative.startswith('.codex/')
                or (not repository_scope and not relative.endswith(('.rs', '.stderr')) and relative != '.infra/style/exceptions.toml')):
            continue
        target = logs / 'source-snapshots' / (record['digest'] + '.bin')
        if target.is_file() and not target.is_symlink():
            continue
        source = tree / safe_path(relative)
        if regular_destination(tree, relative) and source.is_file():
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() == record['digest']:
                archive_source_snapshot(logs, data)


def _task_diff_evidence(tree, before, current, logs, task, *, repository_scope=False):
    evidence = []
    for relative, change in sorted(state.diff_states(before, current).items()):
        if relative.startswith('.codex/') or (not repository_scope and not relative.endswith(('.rs', '.stderr')) and relative != '.infra/style/exceptions.toml'):
            continue
        record = change['before']
        baseline = None
        if record['kind'] == 'absent':
            original = b''
        elif record['kind'] == 'file':
            baseline = logs / 'source-snapshots' / (record['digest'] + '.bin')
            original = baseline.read_bytes() if baseline.is_file() and not baseline.is_symlink() else None
            if original is None:
                try:
                    candidate = git(tree, 'show', before['head'] + ':' + relative)
                except RuntimeError:
                    candidate = None
                if candidate is not None and hashlib.sha256(candidate).hexdigest() == record['digest']:
                    original = candidate
                    baseline = archive_source_snapshot(logs, original)
            if original is not None and hashlib.sha256(original).hexdigest() != record['digest']:
                raise ValueError(f'任务源码快照摘要不符：{baseline}')
        else:
            original = None
        item = {'path': relative, 'change': change['change'],
                'baseline': str(baseline) if original is not None and baseline is not None else None}
        if original is None:
            item['unavailable'] = '旧任务仅有摘要且找不到匹配的起始源码，不得把当前文件或 HEAD 当作原快照'
        else:
            latest = (tree / relative).read_bytes() if change['after']['kind'] == 'file' else b''
            target = logs / 'source-diffs' / task / (hashlib.sha256(relative.encode()).hexdigest() + '.diff')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b''.join(difflib.diff_bytes(difflib.unified_diff,
                original.splitlines(keepends=True), latest.splitlines(keepends=True),
                fromfile=('a/' + relative).encode(), tofile=('b/' + relative).encode())))
            item['diff'] = str(target)
        evidence.append(item)
    return evidence


def rebase_intervening_accepted_changes(before, path, logs):
    """Exclude proven later task edits without discarding this task's edits."""
    before = copy.deepcopy(before)
    journals = sorted(logs.glob('task-*.before.json'))
    start = None
    for journal in journals:
        record = json.loads(journal.read_text())
        if record.get('main_file') != path:
            continue
        accepted = journal.with_name(journal.name.replace('.before.json', '.accepted.json'))
        if accepted.exists():
            start = None
        elif start is None:
            start = journal.name[:9]
    if start is None:
        return before
    for accepted in sorted(logs.glob('task-*.accepted.json')):
        if accepted.name[:9] <= start:
            continue
        record = json.loads(accepted.read_text())
        if record.get('main_file') == path:
            continue
        for relative, change in record.get('changes', {}).items():
            old = before['paths'].get(relative)
            if old is None:
                baseline = dict(before, paths={})
                observed = dict(before, paths={relative: change['before']})
                matches = not state.diff_states(baseline, observed)
            else:
                matches = old == change.get('before')
            if matches:
                before['paths'][relative] = change['after']
    return before


def _org_moves(tree, logs, targets, changes, reads):
    """Check structural evidence before counting a claimed owner migration."""
    moved = []
    for target in targets:
        symbol = target['symbol']
        source, owner, entry = (safe_path(target[key]) for key in ('source', 'owner', 'module_entry'))
        if (not re.fullmatch(r'(?:[A-Za-z_]\w*::)*[A-Za-z_]\w*', symbol, re.ASCII)
                or source == owner or not all(p.endswith('.rs') for p in (source, owner, entry))):
            raise ValueError(f'ORG-001 迁移目标无效：{target}')
        if target['status'] == 'PENDING':
            continue
        if (target['status'] != 'MOVED' or not {source, owner, entry} <= set(reads)
                or not {source, owner} <= changes.keys()
                or not all(regular_destination(tree, p) for p in (source, owner, entry))
                or not (tree / owner).is_file() or not (tree / entry).is_file()):
            raise ValueError(f'ORG-001 缺少实际迁移差异或读取证据：{target}')
        name = re.escape(symbol.rsplit('::', 1)[-1])
        declaration = re.compile(r'\b(?:struct|enum|union|trait|type)\s+(?:r#)?' + name + r'\b')
        original = changes[source]['before']
        if original['kind'] != 'file':
            raise ValueError(f'ORG-001 缺少迁移前声明：{target}')
        baseline = logs / 'source-snapshots' / (original['digest'] + '.bin')
        if not baseline.is_file() or baseline.is_symlink():
            raise ValueError(f'ORG-001 缺少迁移前源码快照：{target}')

        def declarations(path):
            if not path.is_file():
                return 0
            code = state._mask_comments_and_literals(path.read_text(encoding='utf-8'))
            return len(declaration.findall(code))

        # The entry may itself contain an inline parent module. The full
        # review checks exact module nesting and preservation of visibility.
        module = re.escape(Path(owner).stem)
        entry_code = state._mask_comments_and_literals((tree / entry).read_text(encoding='utf-8'))
        if (declarations(baseline) <= declarations(tree / source)
                or not declarations(tree / owner)
                or not re.search(r'\bmod\s+(?:r#)?' + module + r'\s*;', entry_code)):
            raise ValueError(f'ORG-001 未核实原声明移除、目标声明及模块注册：{target}')
        moved.append(target)
    return moved


def review_one(tree: Path, path: str, logs: Path, *, run_agent=run_codex,
               model=None, env=None, mode='fix', repair_findings=None, mechanical_report=None,
               repository_scope=False, refresh_mechanical=None, org_repair=False,
               org_review_targets=None,
               _correction=None, _attempt=1, _response_attempt=1, _owned_inputs=None) -> dict:
    """Accept genuine findings as results; malformed claims are execution errors."""
    path = safe_path(path)
    from rust_style_review_paths import resolve_task, tree_moves, exact_moves
    original_path = path
    resolved = resolve_task(tree, path)
    if resolved:
        path = resolved
    context = project_context(tree, path)
    if _owned_inputs is None:
        owned_inputs = install_inputs(tree)
        owned_inputs.update(install_dependency_context(tree))
    else:
        # A report retry belongs to the same task: do not resample live path
        # dependencies while the agent is correcting evidence for this snapshot.
        owned_inputs = set(_owned_inputs)
    logs.mkdir(parents=True, exist_ok=True)
    expected_rules = state.rule_ids(tree / '.codex/rust-style-rules/rust-coding-standard.md')
    if org_repair:
        expected_rules = {'ORG-001'}
        mechanical_report = None
    rules_digest = standard_source.digest()
    machine_errors = error_diagnostics([item for item in (mechanical_report or {}).get('diagnostics', [])
                                       if item.get('path') == path])
    reuse_completed = not (_correction or repair_findings or machine_errors or org_repair
                           or org_review_targets is not None)
    for artifact in sorted(logs.glob('task-*.accepted.json'), reverse=True) if reuse_completed else []:
        cached = json.loads(artifact.read_text())
        if (cached.get('main_file') != path or cached.get('findings') or cached.get('org_repair')
                or cached.get('repository_scope', False) != repository_scope
                or not (cached.get('mode', 'fix') == mode or mode == 'review')
                or cached.get('rules_digest') not in compatible_rules_digests()
                or cached.get('review_protocol') != REVIEW_PROTOCOL):
            continue
        if set(COPYRIGHT_CONFIGS).intersection(context['paths']).difference(cached['inputs']):
            continue
        current = fingerprint(tree, cached['inputs'])
        if (cached['inputs'].get(INDEX) != current.get(INDEX)
                and compatible_index_change(tree, cached['inputs'].get(INDEX), current.get(INDEX),
                                            cached['inputs'])):
            cached['inputs'][INDEX] = current[INDEX]
        if current == cached['inputs']:
            print(f'    复用已完成审查：{path}；审查记录：{cached["result_path"]}', flush=True)
            return cached
    recovery = None
    truncated_recovery = False
    for artifact in sorted(logs.glob('task-*.before.json'), reverse=True):
        accepted = artifact.with_name(artifact.name.replace('.before.json', '.accepted.json'))
        candidate = json.loads(artifact.read_text())
        if ((candidate['main_file'] != path
                and tree_moves(tree).get(candidate['main_file']) != path)
                or candidate.get('repository_scope', False) != repository_scope):
            continue
        journal_mode = candidate.get('mode')
        if journal_mode is None:
            old_log = artifact.with_name(artifact.name.replace('.before.json', '.log'))
            header = old_log.read_text(errors='replace')[:4096] if old_log.is_file() else ''
            journal_mode = 'review' if 'sandbox: read-only' in header or '\nmode: review\n' in header else 'fix'
        if journal_mode != mode or candidate.get('org_repair', False) != org_repair:
            continue
        # Acceptance closes all earlier failed attempts in this task/mode.
        if accepted.exists():
            break
        if mode == 'fix' or _correction:
            recovery = candidate
            old_log = artifact.with_name(artifact.name.replace('.before.json', '.log'))
            truncated_recovery = (old_log.is_file() and
                                  'Incomplete response returned, reason: max_output_tokens'
                                  in old_log.read_text(errors='replace')[-8192:])
        break
    number = 1
    while (logs / f'task-{number:04d}.json').exists() or (logs / f'task-{number:04d}.log').exists():
        number += 1
    result_path = logs / f'task-{number:04d}.json'
    log_path = result_path.with_suffix('.log')
    print(f'    审查日志：{log_path}', flush=True)
    candidates = set() if org_repair else (
        set(recovery['candidates']) if recovery else state.inline_test_ids(tree, path))
    snapshot_inputs = set(owned_inputs)
    if recovery:
        snapshot_inputs.update(relative for relative in recovery['before']['paths']
                               if relative.startswith('.codex/rust-style-dependencies/'))
    snapshot_paths = snapshot_inputs | set(context['paths']) | set(COPYRIGHT_CONFIGS)
    call_before = state.capture_state(tree, snapshot_paths)
    _archive_task_sources(tree, call_before, logs, repository_scope=repository_scope)
    before = rebase_intervening_accepted_changes(recovery['before'], path, logs) if recovery else call_before
    if recovery:
        original_path = recovery.get('original_main_file', recovery['main_file'])
    if recovery:
        # Refresh only scheduler-owned inputs; retain every interrupted agent edit.
        current = state.capture_state(tree, snapshot_inputs)
        for relative in snapshot_inputs:
            if relative in current['paths']:
                before['paths'][relative] = current['paths'][relative]
    journal = {'main_file': path, 'original_main_file': original_path, 'mode': mode, 'repository_scope': repository_scope, 'before': before,
               'call_before': call_before, 'candidates': sorted(candidates), 'org_repair': org_repair}
    result_path.with_name(result_path.stem + '.before.json').write_text(json.dumps(journal))
    schema = task_schema(path, candidates, logs / 'schemas' / result_path.name, expected_rules,
                         org_repair=org_repair)
    if _correction:
        cumulative = state.diff_states(before, call_before)
        document = json.loads(schema.read_text())
        changed = document['properties']['changed_paths']
        changed['minItems'] = changed['maxItems'] = len(cumulative)
        if cumulative:
            alternatives = []
            for relative in sorted(cumulative):
                item = copy.deepcopy(changed['items'])
                item['properties']['path'] = {'type': 'string', 'enum': [relative]}
                alternatives.append(item)
            changed['items'] = {'anyOf': alternatives}
        schema.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n')
    command = ['codex', 'exec', '--ephemeral', '-C', str(tree), '--output-schema',
               str(schema), '--output-last-message', str(result_path)]
    command += ['--sandbox', 'read-only' if mode == 'review' or _correction else 'workspace-write']
    if model:
        command += ['--model', model]
    command.append('-')
    task = ('本次是 ORG-001 定向编辑，完整逐文件审查由独立任务负责。'
            '优先定位声明、impl、私有测试和模块入口，分段阅读后立即落地第一块补丁。'
            '已有工作树改动是本次基线。除非调度器提供恢复差异，不读取相对 HEAD 的整文件 diff。'
            '遵循已安装技能的源码编辑约束。' if org_repair else '使用 $qubit-rust-style-file-review')
    prompt = (f'{task}，主审 main_file: {path}\n'
              f'mode: {mode}\n规则：.codex/rust-style-rules/{RULES.name}\n'
              f'crate_root: {crate_root(tree, path).relative_to(tree)}\n'
              '只审阅和修正 Rust 风格，保持行为、公开 API 和原有功能目的。'
              '不运行 Cargo、Clippy、项目 alignment、测试或依赖解析；本次 worker 也不运行 rustfmt、cargo fmt 或其他自动格式化命令。'
              '尤其不得通过格式化 src/lib.rs、mod.rs 或测试入口递归改写无关子模块；全项目自动格式化由集成后的 alignment 统一执行。'
              '本次输入覆盖技能默认流程中的局部格式复查，只修正主文件直接相关的源码结构、文档和测试。'
              '不修改 manifest、锁文件、'
              'Git HEAD、暂存区和审查输入，不提交或推送。只允许与主文件直接相关的 Rust 改动，'
              '以及与本次实际改动的 .rs 同路径同名的 UI 诊断 .stderr 配套快照；'
              '若主 fixture 已在此前任务修改，本轮也可仅补齐同名 .stderr 的行号：'
              '必须实际读取两者，保持诊断内容和代码片段不变，并报告快照真实净差异，'
              '不为满足配套校验而制造额外 Rust 改动。'
              '读取并同步快照中的源码位置和片段，保留原有预期错误契约，不扩大为其他非 Rust 文件修改。'
              '必要的拆分、测试迁移和模块注册必须报告理由；阅读相关上下文后再修改。'
              'VERIFY-001 标记 N/A，alignment 和编译器纯语法检查由合并后的调度器完成。'
              '不能安全修正的风格项如实写入 unresolved，可以返回 FAIL，不要为结束任务伪报通过。'
              'changed_paths 记录相对本任务起始快照的净差异，恢复和报告校正沿用同一快照；'
              '不得使用 git diff HEAD 的历史改动清单，已撤销或任务开始前的修改不计入。'
              'read_paths 记录所有读取的仓库相对路径。输出符合 schema 的 JSON。\n'
              '逐文件或按小批次读取源码，大文件分段读取；不要一次输出全仓文件清单或多份完整规则。'
              'JSON 证据简明具体，避免重复大段规则原文。\n'
              '依赖源码索引：.codex/rust-style-dependencies/index.json；'
              'ATTR-001 的返回类型属性、COMP-001 的资源类型和移动语义必须优先核对索引中准确版本的源码。'
              '这些副本只读，read_paths 使用副本的仓库相对路径；不要猜测不同版本的类型属性，'
              '没有提供的版本仍如实报告缺失上下文，不访问网络查找替代版本。\n'
              '标准库源码位于索引 standard_library.root，来自项目当前已安装工具链的 rust-src；'
              'proc_macro 源码位于 standard_library.additional_sources.proc_macro.root 下的 proc_macro/src；'
              '核对 Future、Pin、Box、Arc 等类型时读取该目录下 core/alloc/std 的实际定义及必要的重导出。'
              '不要因第三方 dependencies 列表没有 std/core 就报告缺少标准库；'
              '若 standard_library.missing 存在，仅在具体适用项确实依赖缺失源码时保留未解决项。'
              '类型别名自身不是函数，也没有独立的类型级 must_use 契约；'
              '只含别名时不要虚构需要添加函数属性的对象，调用方的实际返回类型按各自任务核对。\n'
              'inline_tests 只覆盖下面指定的原始候选；不把已位于其他子文件的测试追加进来。'
              '候选为空时返回 []，其余读取的测试文件仍由各自主文件任务审查。\n'
              'inline_tests 原始候选：\n' + ('\n'.join(sorted(candidates)) if candidates else '[]'))
    if repository_scope:
        prompt = prompt.replace(
            '本次输入覆盖技能默认流程中的局部格式复查，只修正主文件直接相关的源码结构、文档和测试。',
            '本次输入覆盖技能默认流程中的局部格式复查。')
        start = prompt.index('不修改 manifest、锁文件、')
        end = prompt.index('VERIFY-001 标记', start)
        prompt = prompt[:start] + (
            '用户明确授权覆盖技能默认范围：主文件由 Analyzer 选定，但必须完成全部规则的全文审查。'
            '本次可按实际需要在仓库内修改任意普通项目文件，包括新增、删除、移动、重命名、跨 crate 修改、'
            'manifest、锁文件、文档及非 Rust 文件；不受主文件、命中文件清单、crate 或文件类型限制。'
            '保留行为、公开 API 和用户原有改动，先读取已有文件并逐项报告真实净差异及理由。'
            '禁止修改 Git HEAD、暂存区、Git 路径、.codex 审查输入、忽略文件或仓库外文件；'
            '禁止符号链接及路径逃逸，不提交或推送。'
        ) + prompt[end:]
    if mode == 'fix' and not _correction and not org_repair:
        prompt += ('\n这是多个文件任务共用的隔离 worker，工作树已有差异是预期状态，包含用户原有及先前任务成果。'
                   '以本次调用时的文件内容为起点增量修正，保留已有改动，不能仅因已有未提交差异而放弃；'
                   '无需清理工作树、提交或重新确认授权，调度器会核验相对任务快照的净差异。'
                   '\nfix 模式发现问题后应实际修正并复核。不能仅因移动代码较多或需要修改关联文件而放弃；'
                   '允许为完成主文件风格修正而修改、拆分、迁移或删除直接相关的 Rust 文件，'
                   '同步模块入口、引用和测试发现。先读取相关上下文，确认行为和公开 API 保持不变。'
                   '主文件不是唯一可修改路径；同 crate 内与本次修正直接相关的 trait 声明、返回类型定义等 Rust 文件也已获准修改，'
                   '须实际读取并逐项报告改动理由，不能仅因声明位于 src/lib.rs 或其他文件就断言越权。'
                   '确实无法保持行为或缺少必要信息时，提供具体证据和所需条件，保留 unresolved。'
                   '\nORG-001：逐个类型连同其 impl、属性和文档提取到 snake_case 文件，'
                   '先保持原有公开路径，在原入口用 mod 与 pub use 重导出，内部协作用明确的 super/crate 导入保持可见性。'
                   '互相引用、marker trait、sealed 边界及类型数量多，都应通过局部模块边界处理；'
                   '不能仅说明可以拆分而不实施，也不要扩大公开 API。'
                   '\n适用的远程 DOC-003 正文：\n' + rule_section('DOC-003'))
        if candidates:
            prompt += ('\n发现内嵌测试后，先核对测试函数、所用 helper 与实际访问边界。'
                       '确认可迁移的一组后立即应用补丁，移除源端代码、补齐目标导入并注册目标模块，再继续下一组。'
                       '保留测试行为、属性和 feature gate；确需私有访问的测试按规则保留，不扩大可见性。'
                       '在本次调用处理全部可独立迁移的候选，其他规则仍须逐项复核。')
        if ('tests' in Path(path).parts
                or any(item.get('id') in ('TEST-002', 'TEST-003')
                       for item in repair_findings or [] if isinstance(item, dict))):
            prompt += ('\nTEST-002/TEST-003：先核对 Cargo.toml 的 autotests 和显式 [[test]] 配置。'
                       '对于默认自动发现的 tests/<target>.rs，若需保留原测试目标名，'
                       '可迁移为 tests/<target>/main.rs；例如 tests/node_bridge.rs 移到 '
                       'tests/node_bridge/main.rs 后目标名仍为 node_bridge，无须修改 manifest。'
                       'main.rs 是 TEST-003 明确允许的 Cargo 入口，可直接保留原测试函数以保持测试过滤名称；'
                       '不要仅因改成 *_tests.rs 会改变目标名就断言无法修复。'
                       '保留 crate 级属性、feature gate、测试函数和配置语义；'
                       '检查并同步 mod 声明以及 include_str!、include_bytes! 等相对路径，确保仍指向原资源，'
                       '不得用 #[path] 或 include! 重定向 Rust 测试源码。'
                       '显式 [[test]] 的 name/path/required-features 或 autotests=false 可能使该方案不适用，'
                       '必须按实际配置判断；若确需修改 manifest 才能保持发现行为，提供具体证据并保留 unresolved。')
        if repair_findings:
            prompt += ('\n这是未解决风格项的修复续跑，历史发现不是规则依据，必须重新对照当前规则和源码逐项核实。'
                       '先阅读并处理已确认的未解决项，再复核全文件和全部规则；已有合规改动直接保留。'
                       '对跨文件迁移，先定位源块边界和目标模块入口，再用有明确上下文的补丁移动完整代码块并注册模块。'
                       '补丁上下文不匹配时，复读失败位置并缩小补丁范围；已迁入的内容逐项与源块核对后移除源端。'
                       '带位置的发现须先按文件、行列及上下文确认命中声明的种类、所属类型或模块和名称；'
                       '不得用同名方法代替字段等其他声明，也不得仅因同名声明已合规而判定误报。'
                       '发现误报时在对应规则证据中解释并更正结论，不得按错误要求修改代码。'
                       '例如 IMPORT-001 要求逐项导入，同模块多个独立 use 本身不违规；'
                       'DOC-003 的示例要求按规则适用范围判断，不因类型私有就自动要求公开类型的完整示例。'
                       '处理以下发现，不能只重复上一轮未修复的理由：\n'
                       + json.dumps(repair_findings, ensure_ascii=False))
            if candidates and any(item.get('id') in INLINE_TEST_RULES for item in repair_findings):
                moves = pending_inline_test_moves(tree, path, logs, candidates=candidates)
                priority = ('优先修复已定位的内嵌测试。本任务覆盖技能默认审查顺序。'
                            '读取适用规则和项目约定后，先读下列候选所在的测试块、所需 helper 与目标模块入口。'
                            '核对一组后立即迁移，再处理下一组；随后复核全文件和全部规则。'
                            '每批同步移除源块、补齐目标导入并核对模块注册，保留原测试体、属性和 feature gate。'
                            '在本次调用处理全部可独立迁移的候选；依赖私有实现的测试按规则保留并逐项说明。'
                            '下列历史证据只用于安排顺序，须按当前源码核实，不能替代本次规则与候选报告。\n'
                            + json.dumps(moves, ensure_ascii=False) + '\n')
                if moves:
                    prompt = priority + prompt
            if any(item.get('id') == 'IMPORT-001' for item in repair_findings
                   if isinstance(item, dict)):
                prompt += ('\nIMPORT-001 续修：相邻同组导入被空行分隔时，先合组，再核对合组后的 rustfmt 顺序。'
                           '扫描时排序证据按原有分组生成，合组后以完整的新组为单位排序。')
            if any(item.get('id') == 'ATTR-001' for item in repair_findings if isinstance(item, dict)):
                prompt += ('\nATTR-001 续修：先按当前规则核对实际返回类型和属性，已有类型级或 trait 级 must_use 覆盖时不要重复添加；'
                           '不能因为返回 Future、Result 等类型就跳过重复属性检查。确需 trait 方法属性时，读取并修正直接相关的 trait 声明，'
                           '不要用 impl 属性替代，也不要因主文件不是声明文件而反复报告授权不足。'
                           '仅与主文件无关的其他 API 问题不应作为本任务的阻塞项。')
                prompt += ('第三方 trait 声明是只读上下文；仅允许修正本项目拥有的声明。'
                           '不能把第三方声明本身的属性缺失当作当前 crate 的违规，'
                           '也不要为了修改第三方 trait 而反复报告本项目授权不足；'
                           '当前实现中不合法或重复的属性仍须按规范核实处理。')
            if any(item.get('id') in ('ORG-001', 'ORG-002') for item in repair_findings
                   if isinstance(item, dict)):
                prompt += ('\nORG 拆分续修：本次调用应完成所有可独立迁移的类型或类型别名；跨轮次和 resume 共用有限调用额度，'
                           '不要主动按每轮一个类型安排后续调用。逐个处理'
                           '可独立迁移的类型或类型别名，将其完整声明、文档、属性和实现移到所有者文件，'
                           '同步模块注册、显式导入与必要的最小可见性，保持原入口路径。'
                           '先处理依赖最少的 ABI 类型别名、句柄包装等，再处理较大的实现类型；'
                           '不要因最大类型尚未能整体拆出而让所有较小类型原地不动。'
                           '剩余项继续记入 unresolved，已完成部分报告真实 changed_paths；'
                           '部分迁移或类型数量下降不会补充调用额度；确有阻塞时提供具体证据，不要把部分完成伪报为全部通过。'
                           'ORG-002 独立检查声明和 inherent impl 的归属；'
                           '二者已经同处一文件时，不能仅因尚未满足 ORG-001 就同时判 ORG-002 失败。')
            if any(item.get('id') == 'METHOD-001' for item in repair_findings
                   if isinstance(item, dict)):
                prompt += ('\nMETHOD-001 续修要求：实际重排同一 inherent impl 内的完整方法块，'
                           '连同文档、属性和 cfg 一起移动，保留签名、函数体及原可见性。'
                           '先构造器/工厂，再其他方法；各组按 pub、受限可见性、private 排序，'
                           '同一可见性内再按规则排列 getter、setter 和相关方法。'
                           '不移动 trait 方法，不跨不同泛型约束的 impl 搬移方法。'
                           '方法多或文件长不构成放弃理由；分段读取并分批移动，'
                           '核对移动前后方法集合与函数体一致，不得只报告需要重排而不实施。')
            if any(item.get('id') == 'COMP-001' for item in repair_findings
                   if isinstance(item, dict)):
                prompt += ('\nCOMP-001 续修要求：把发现中的具体职责边界转成最小可审查改动。'
                           '优先将已有独立阶段的连续代码块原样提取到有明确职责的私有 helper；'
                           '保持调用顺序、分支条件、早退和状态更新顺序不变，必要时通过显式可变引用传递共享状态。'
                           '逐项核对提取前后的输入、输出及副作用。不要以“循环仍较大”“共享状态较多”'
                           '或“本任务不能运行测试/编译”为由重复保留相同的 COMP-001；本 worker 的验证限制是已知约束，'
                           '不妨碍按代码结构完成局部拆分。若重新检查后已不存在可由规则支持的具体复杂度信号，'
                           '应给出可观察证据并将规则判为 PASS，而不是沿用旧的 unresolved。')
    if repository_scope:
        prompt = prompt.replace(
            '允许为完成主文件风格修正而修改、拆分、迁移或删除直接相关的 Rust 文件，',
            '允许为完成风格修正而修改、拆分、迁移或删除普通项目文件，')
        prompt = prompt.replace(
            '主文件不是唯一可修改路径；同 crate 内与本次修正直接相关的 trait 声明、返回类型定义等 Rust 文件也已获准修改，',
            '主文件不是唯一可修改路径；跨 crate 的声明、类型定义及其他普通项目文件也已获准修改，')
        prompt = prompt.replace(
            '必须按实际配置判断；若确需修改 manifest 才能保持发现行为，提供具体证据并保留 unresolved。',
            '必须按实际配置判断；若确需修改 manifest 才能保持发现行为，实际修正并报告理由。')
    if recovery:
        pending = state.diff_states(before, state.capture_state(tree, snapshot_paths))
        prompt += ('\n相对本任务起始快照的现有累计净差异（不是相对 HEAD）：'
                   + json.dumps({key: value['change'] for key, value in pending.items()}, ensure_ascii=False))
        prompt += ('\n恢复任务包含此前遗留的改动。必须分批实际读取累计差异中的每个既有文件，'
                   '核对与主文件的关系并逐项记录 read_paths 和修改理由；纯移动旧端可由调度器证据证明，但必须读取新端，'
                   '不能把“出现在差异清单中”当作修改理由，也不能把任务开始前的用户改动撤销。')
        prompt += ('\n本任务原始快照优先于技能中“本次调用开始”的默认表述；'
                   '恢复与只读校正仍须报告上述全部累计净差异，不能仅报告本次进程的新增改动。'
                   'changed_paths 必须包含每个实际变化路径，即使其位于其他 crate；'
                   '是否获准合入由调度器另行校验，不得通过漏报隐藏越界路径。')
        prompt += '\n调度器已核实的唯一纯移动（旧路径无需伪造读取，新路径仍须实际读取）：' + json.dumps(exact_moves(pending), ensure_ascii=False)
        evidence = _task_diff_evidence(tree, before, call_before, logs, result_path.stem,
                                       repository_scope=repository_scope)
        evidence = [item for item in evidence if item['path'] not in exact_moves(pending)]
        prompt += ('\n原任务起始源码及真实累计差异（分批实际读取以下 baseline/diff 文件；'
                   '这些调度器证据位于仓库外，不填入 read_paths，实际仓库源码仍须记录读取路径）：\n'
                   + json.dumps(evidence, ensure_ascii=False))
    if org_repair:
        prompt += ('\n本次只做 ORG-001 定向迁移及其所需的模块、导入和私有测试调整。'
                   '全文审查和其他规则由下一任务处理；inline_tests 返回 []。'
                   '保留主文件作为全文复核入口，必要时可只保留模块声明和重导出。'
                   '按下列未解决证据定位仍在原处的类型，优先完成这些目标，不把时间花在文档、排序或其他类型上。'
                   '每个目标在 org_targets 中记录限定类型名 symbol、原声明文件 source、目标 snake_case 文件 owner、'
                   '包含目标 mod 声明的文件 module_entry，以及 MOVED 或 PENDING。所有路径相对仓库。'
                   '迁移完整声明、固有实现、相关 trait impl 与 Drop，并让访问私有字段的测试随所有者移动；'
                   '注册模块并用最小可见性保持原路径。用小补丁完成迁移，优先保留原函数体。'
                   '内联父模块较大时，保留父模块中的独立 helper，先把类型与完整 impl 移入父模块子目录，'
                   '通过父模块重导出。子模块可引用父模块的 private helper。'
                   '父模块之外仍需要的受限接口应使用指向原可见祖先的 pub(in ...)；不要扩大到整个 crate。'
                   '报告迁移 PENDING 时说明具体阻塞和实际尝试，不能只说迁移尚未完成。'
                   'MOVED 必须核对原声明已移除、目标声明已落地并注册；仍受阻则记录 PENDING 和具体原因。'
                   '如历史发现有误，按现有代码给出证据并返回 PASS。\n'
                   + json.dumps(repair_findings, ensure_ascii=False))
    if org_review_targets is not None:
        prompt += ('\n这是 ORG-001 定向迁移后的全文复核。按完整规则审查主文件；'
                   '实际读取仍存在的迁移源文件、所有者文件和模块入口，单独核对完整 impl、Drop、'
                   '私有访问测试、cfg 与原入口的可见性，并记录到 read_paths。'
                   '如路径后续移动，依据当前模块布局说明实际路径。\n'
                   + json.dumps(org_review_targets, ensure_ascii=False))
    prompt += ('\n本任务按已安装的规范快照验收，rules 必须恰好逐项报告这些 ID，不能遗漏、重复或新增：'
               + json.dumps(sorted(expected_rules))
               + '。不得把“尚未审查”当作已确认违规；未核验的规则也不得判 PASS，须继续分段读取和核实。')
    if _response_attempt > 1 or truncated_recovery:
        prompt += ('\n上次响应因 max_output_tokens 截断；沿用原始任务快照和全部现有改动继续完成，'
                   '不要从头重复大批输出，优先完成必要读取及简洁的最终 JSON 报告。')
    if _correction:
        prompt += ('\n报告校正：上次报告未通过实际差异核验：' + _correction
                   + '\n现在仅进行只读报告校正，不允许新增、修改或删除任何工作树文件。'
                   '按校正原因核对实际存在且必要的相关文件，再根据累计真实差异重新报告完整 changed_paths、'
                   'read_paths、理由及规则证据。不要为重写报告重复改写已合规源码，'
                   '不得捏造读取记录或无关改动的关系；无法安全完成则如实说明。')
    if mechanical_report is not None:
        prompt += ('\n确定性分析结果（独立工具证据，不替代全文阅读和语义审查）：'
                   + json.dumps({'report_path': mechanical_report.get('report_path'),
                                 'diagnostics': [item for item in mechanical_report.get('diagnostics', [])
                                                 if item.get('path') == path],
                                 'coverage': [item for item in mechanical_report.get('coverage', [])
                                              if item.get('path') == path]}, ensure_ascii=False)
                   + '\n机械 pass 仅适用于对应子检查，不表示整条规则通过；继续逐规则评估其余语义要求。')
    diagnostics = [item for item in (mechanical_report or {}).get('diagnostics', [])
                   if item.get('path') == path]
    prompt += diagnostic_context(tree, path, diagnostics, logs)
    if not repository_scope:
        prompt += ('\n配套迁移授权覆盖上述非 Rust 限制：仅允许将 .infra/style/exceptions.toml 的现有 path 随唯一纯 Rust 移动同步；'
                   '不得新增/删除例外或修改 rule、reason、注释等内容；实际读取配置并报告真实净差异和理由。')
    prompt += ('\n项目配置上下文（不能以默认 rg 搜不到隐藏目录为缺失依据）：'
               + json.dumps(context, ensure_ascii=False)
               + '\n配置上下文是调度器从工作树直接读取的权威证据：若 exception_config 为 null，'
                 '表示 .infra/style/exceptions.toml 不存在、项目未配置例外；matching_exceptions 为空是已核实的无匹配例外，'
                 '不得将其记为 unresolved 或要求读取不存在的路径。只有 exception_config 给出实际路径时才读取该配置；'
                 'required_reads 为空时不要求读取例外配置。'
               + '\n必须实际读取 required_reads 中的例外配置，核对适用的 rule/path/reason；'
                 'matching_exceptions 是项目已有策略，逐项核实其适用性；'
                 '不得为消除已豁免的诊断而移动、重命名或删除源码，不得删除例外。'
                 '其他未豁免的规则仍须审查。'
                 '不得仅凭搜索结果宣称不存在白名单。测试 fixture 的负向诊断目的必须引用实际 harness/expectation 证据，不能推测。')
    prompt += '\n\n' + EDITING_POLICY.read_text()
    outcome = run_agent(command, log_path, prompt, env)
    if outcome.returncode:
        tail = log_path.read_text(errors='replace')[-8192:] if log_path.is_file() else ''
        truncated = 'Incomplete response returned, reason: max_output_tokens' in tail
        if truncated and _response_attempt <= config.max_retries():
            print(f'    响应被 max_output_tokens 截断，保留原快照重试（{_response_attempt}/{config.max_retries()}）；日志：{log_path}', flush=True)
            return review_one(tree, path, logs, run_agent=run_agent, model=model, env=env,
                              mode=mode, repair_findings=repair_findings, mechanical_report=mechanical_report, _correction=_correction,
                              _attempt=_attempt, _response_attempt=_response_attempt + 1,
                              _owned_inputs=owned_inputs, repository_scope=repository_scope,
                              refresh_mechanical=refresh_mechanical, org_repair=org_repair,
                              org_review_targets=org_review_targets)
        detail = f'（max_output_tokens 截断，已达到重试上限 {config.max_retries()} 次）' if truncated else ''
        raise AgentExecutionError(outcome.returncode, log_path, tail, detail)
    result = json.loads(result_path.read_text())
    targets = result.pop('org_targets', None) if org_repair else None
    after = state.capture_state(tree, snapshot_paths)
    changes = state.diff_states(before, after)
    protected = sorted(set(changes) & snapshot_inputs)
    if protected:
        raise ValueError(f'禁止修改审查输入：{protected}')
    state.apply_reported_move_hints(changes, result, tree, before['head'])
    call_changes = state.diff_states(call_before, after)
    if _correction and call_changes:
        raise ValueError('报告校正修改了工作树；现场与原任务快照保留，可 resume')
    if mode == 'review' and call_changes:
        raise ValueError('只读审查修改了工作树')
    exception_baseline = None
    policy = changes.get('.infra/style/exceptions.toml', {})
    if policy.get('before', {}).get('digest'):
        snapshot = logs / 'source-snapshots' / (policy['before']['digest'] + '.bin')
        if snapshot.is_file() and not snapshot.is_symlink():
            exception_baseline = snapshot.read_bytes()
    state.validate_style_paths(changes, tree=tree, main_file=path,
                               repository_scope=repository_scope, exception_baseline=exception_baseline)
    if repository_scope:
        # Ignored paths may be absent from Git status; reject unsafe claims before
        # reconciliation can discard them as having no observable task difference.
        state.validate_style_paths([item['path'] for item in result.get('changed_paths', [])],
                                   tree=tree, repository_scope=True)
    context_aliases = {}
    try:
        missing = set(context['required_reads']) - set(result.get('read_paths', []))
        if missing:
            raise ValueError(f'未读取适用规则依赖的项目配置：{sorted(missing)}')
        if org_review_targets is not None:
            migration_paths = {safe_path(item[key]) for item in org_review_targets
                               if item['status'] == 'MOVED'
                               for key in ('source', 'owner', 'module_entry')}
            missing = {relative for relative in migration_paths - set(result['read_paths'])
                       if (tree / relative).is_file()}
            if missing:
                raise ValueError(f'全文复核未读取 ORG-001 迁移涉及的文件：{sorted(missing)}')
        adjustments = state.reconcile_reported_changes(changes, result, discard_unchanged=True)
        state.validate_review_result(result, path, changes, candidates, expected_rules,
                                     check_validation_history=False, allow_findings=True)
        stale = [relative for relative in result['read_paths']
                 if relative.startswith('.codex/rust-style-dependencies/')
                 and relative not in owned_inputs]
        if stale:
            active = json.loads((tree / INDEX).read_text())
            replacements = {}
            for retired in stale:
                parts = Path(retired).parts
                # Content-addressed sources are <context>/<package>/<hash>/<file>.
                if len(parts) < 5:
                    continue
                standard = active.get('standard_library', {})
                records = [*active.get('dependencies', []), standard,
                           *standard.get('additional_sources', {}).values()]
                for record in records:
                    root = record.get('root', '')
                    if Path(root).parts[:-1] == parts[:3]:
                        candidate = (Path(root) / Path(*parts[4:])).as_posix()
                        if candidate in owned_inputs:
                            replacements[retired] = candidate
                            if (regular_destination(tree, retired) and (tree / retired).is_file()
                                    and regular_destination(tree, candidate)
                                    and (tree / retired).read_bytes() == (tree / candidate).read_bytes()):
                                context_aliases[retired] = candidate
            stale = [relative for relative in stale if relative not in context_aliases]
            if stale:
                missing_paths = [p for p in stale if p not in replacements and
                                 (not regular_destination(tree, p) or not (tree / p).is_file())]
                retired_paths = [p for p in stale if p not in missing_paths]
                messages = []
                if missing_paths:
                    messages.append(f'报告的依赖读取路径不存在或不属于当前快照：{missing_paths}；'
                        '这些路径仅用于指出报告错误，不得要求读取该路径；从 read_paths 删除未实际读取的路径，'
                        '依据项目模块和当前索引查找实际必要的定义；确实缺少必要上下文时说明具体依据。')
                if retired_paths:
                    messages.append(f'使用过期依赖上下文：{retired_paths}；旧路径仅用于诊断，'
                        '按当前 index 查找实际必要的定义；当前可读取的替代路径：'
                        + json.dumps(replacements, ensure_ascii=False))
                raise ValueError('；'.join(messages))
        state.validate_scope(path, changes, result, tree, crate_root(tree, path),
                             repository_scope=repository_scope)
        validate_diagnostic_responses(result, diagnostics)
        if org_repair:
            if not (tree / path).is_file():
                raise ValueError('ORG-001 定向迁移须保留全文复核入口')
            if not isinstance(targets, list) or any(
                    not isinstance(item, dict)
                    or set(item) != {'symbol', 'source', 'owner', 'module_entry', 'status'}
                    or not all(isinstance(value, str) for value in item.values())
                    for item in targets):
                raise ValueError('ORG-001 缺少结构化迁移目标')
            moved = _org_moves(tree, logs, targets, changes, result['read_paths'])
            status = result['rules'][0]['status']
            pending = [item for item in targets if item['status'] == 'PENDING']
            if (status not in ('PASS', 'FIXED', 'FAIL') or
                    (status == 'FIXED' and not moved) or
                    (status != 'FAIL' and pending) or
                    (status == 'FAIL' and not pending) or
                    any(item['id'] != 'ORG-001' for item in result['unresolved'])):
                raise ValueError('ORG-001 迁移目标与规则结论不一致')
    except ValueError as error:
        if _attempt > config.max_retries():
            raise ValueError(f'审查报告校正达到重试上限 {config.max_retries()} 次仍未通过：{error}；日志：{log_path}') from error
        correction = str(error)
        if call_changes and refresh_mechanical is not None:
            # The correction is read-only. Use diagnostics from the snapshot
            # it can inspect, including any checks exposed by the source edit.
            mechanical_report = refresh_mechanical(changes)
            if correction.startswith('未逐条回应命中符号的机械诊断'):
                correction = '机械诊断已按当前源码刷新；重新核对对应规则的诊断回应和结论。'
        print(f'    报告校正第 {_attempt + 1} 次：{correction}；原日志：{log_path}', flush=True)
        return review_one(tree, path, logs, run_agent=run_agent, model=model, env=env,
                          mode=mode, repair_findings=repair_findings, mechanical_report=mechanical_report,
                          _correction=correction, _attempt=_attempt + 1,
                          _response_attempt=_response_attempt, _owned_inputs=owned_inputs, repository_scope=repository_scope,
                          refresh_mechanical=refresh_mechanical, org_repair=org_repair,
                          org_review_targets=org_review_targets)
    if adjustments:
        result['report_adjustments'] = adjustments
        print(f'    报告核对：剔除无任务净差异的声明：{[item["path"] for item in adjustments]}；'
              f'原始报告保留：{result_path}', flush=True)
    result['findings'] = list(result['unresolved'])
    for rule in result['rules']:
        if rule['status'] == 'FAIL' and not any(item['id'] == rule['id'] for item in result['findings']):
            result['findings'].append({'id': rule['id'], 'path': path, 'evidence': rule['evidence']})
    result['project_context'] = context
    result['original_main_file'] = original_path
    result['resolved_main_file'] = path
    result['verified_moves'] = exact_moves(changes)
    result['changes'] = changes
    if context_aliases:
        # Keep actual read_paths intact, and fingerprint their verified current
        # equivalents so a later active-source edit invalidates this result.
        result['dependency_context_aliases'] = context_aliases
    result['result_path'] = str(result_path)
    result['inputs'] = fingerprint(tree, [path, *result['read_paths'], *changes,
                                         *context_aliases.values(), *context['paths'], *COPYRIGHT_CONFIGS,
                                         '.codex/rust-style-dependencies/index.json'])
    result['rules_digest'] = rules_digest
    result['rules_source'] = standard_source.provenance()
    result['mode'] = mode
    result['repository_scope'] = repository_scope
    result['review_protocol'] = REVIEW_PROTOCOL
    if org_repair:
        result.update(org_repair=True, org_targets=targets, org_moves=moved)
    result_path.with_name(result_path.stem + '.accepted.json').write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    return result

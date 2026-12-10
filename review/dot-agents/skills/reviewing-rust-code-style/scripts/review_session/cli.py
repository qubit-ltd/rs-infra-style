"""Explicit review transitions. Records prove coverage, not understanding or honesty."""
import argparse
import json
import math
import rust_style_standard as standard
from pathlib import Path
import secrets
import shlex
import sys
import time

from .storage import (Invalid, atomic_write, check_roots, digest, entry, load,
                      locked, manifest, no_links, preflight, regular_bytes, rust_scope,
                      require, rules, save)


REVIEW_VALIDATIONS = {'mechanical', 'semantic'}
FIX_VALIDATIONS = REVIEW_VALIDATIONS | {'alignment', 'diff', 'compile'}
DEFAULT_RULES = None  # Resolved from GitHub main at invocation time, never bundled references.


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Invalid(message)


def parser():
    root = Parser(description='可恢复的逐文件 Rust 审查会话')
    commands = root.add_subparsers(dest='command', required=True, parser_class=Parser)
    fields = {
        'preflight': ('repo',), 'init': ('repo', 'source'), 'next': ('worker',),
        'read': ('worker',), 'record': ('worker', 'token', 'note'),
        'rule': ('worker', 'id', 'status', 'evidence'), 'finish-file': ('worker',),
        'refresh-file': ('worker', 'evidence'),
        'block': ('worker', 'reason'), 'exclude': ('worker', 'reason'), 'requeue': ('path', 'reason'), 'sync': (),
        'repository-rule': ('id', 'status', 'evidence'),
        'validation': ('name', 'status', 'evidence'), 'status': (), 'verify': (),
        'report': (), 'heartbeat': (),
    }
    for name, required in fields.items():
        child = commands.add_parser(name)
        if name != 'preflight':
            child.add_argument('--session', required=True)
        for field in required:
            child.add_argument('--' + field, required=True)
        if name == 'init':
            child.add_argument('--rules', help='显式自定义测试索引；默认核对 GitHub main 完整规范')
            child.add_argument('--mode', choices=('review', 'fix'), default='review')
            child.add_argument('--dirty-approval')
        if name == 'read':
            child.add_argument('--max-chars', type=int, default=4000)
        if name == 'next':
            child.add_argument('--path', help='只领取派单中的指定 Rust 文件路径')
        if name == 'status':
            child.add_argument('--human', action='store_true')
        if name == 'verify':
            child.add_argument('--require-passing', action='store_true')
        if name == 'heartbeat':
            child.add_argument('--record', action='store_true')
    return root


def event(state, action, **details):
    state['events'].append({'time': time.time(), 'action': action, **details})


def fresh(meta):
    return {'meta': meta, 'state': 'pending', 'owner': None, 'records': [],
            'offset': 0, 'read_complete': False, 'offered': None, 'rules': {}, 'reason': None}


def source_list(state):
    return {'included': list(state['files']), 'excluded': state['excluded_scope']}


def save_source_list(directory, state):
    atomic_write(directory / 'rust-source-list.json',
                 (json.dumps(source_list(state), ensure_ascii=True, indent=2) + '\n').encode())


def require_source_list(state):
    path = Path(state['session']) / 'rust-source-list.json'
    try:
        saved = json.loads(regular_bytes(path))
    except (OSError, ValueError, UnicodeError) as error:
        raise Invalid('Rust 源文件清单不存在或损坏；先 sync') from error
    require(saved == source_list(state), 'Rust 源文件清单与会话状态不一致；先 sync')


def default_sources(directory):
    primary = directory / 'rust-coding-standard.md'
    return [str(primary), *(str(path) for path in sorted(directory.rglob('*'))
                            if path.is_file() and path != primary)]


def source_metadata(directory):
    data = json.loads((directory.parent / 'manifest.json').read_text())
    return {key: data[key] for key in ('repository', 'branch', 'commit', 'source')}


def refresh_standard(state):
    # Explicit --rules fixtures remain local and cannot claim default coverage.
    legacy = str(state['rules_path']).endswith('/references/rust-coding-standard.md')
    if state.get('standard_source') or legacy:
        directory = standard.current_snapshot(refresh=True)
        state['rules_path'] = str(directory / 'rust-coding-standard.md')
        state['rules_sources'] = default_sources(directory)
        state['standard_source'] = source_metadata(directory)


def initialize(args):
    directory = no_links(args.session)
    require(Path(args.session).is_absolute(), '--session 必须是绝对路径')
    repo, source = no_links(args.repo), no_links(args.source)
    ident = check_roots(repo, source, directory)
    original = preflight(source)
    require(not original['dirty'] or args.dirty_approval == original['dirty_fingerprint'],
            '原工作树有改动；必须先展示 preflight 并取得用户对精确 dirty_fingerprint 的许可')
    require(not preflight(repo)['dirty'], '隔离工作树基线必须干净')
    authority = None
    if args.rules is None:
        standard_directory = standard.current_snapshot(refresh=True)
        rule_path = no_links(standard_directory / 'rust-coding-standard.md')
        sources = default_sources(standard_directory)
        authority = source_metadata(standard_directory)
    else:
        rule_path = no_links(args.rules)
        sources = [str(rule_path)]
    ids, rule_digest = rules(rule_path, sources[1:])
    files, excluded = rust_scope(repo)
    state = {'version': 2, 'session': str(directory), 'repo': str(repo), 'source': str(source),
             'head': ident['head'], 'common': ident['common'], 'mode': args.mode,
             'rules_path': str(rule_path), 'rules_sources': sources, 'rules': ids, 'rules_digest': rule_digest,
             'standard_source': authority,
             'files': {name: fresh(meta) for name, meta in files.items()}, 'excluded_scope': excluded,
             'repository_rules': {}, 'validations': {}, 'events': [], 'last_report': None,
             'dirty_approval': args.dirty_approval, 'source_fingerprint': original['dirty_fingerprint']}
    event(state, 'init', source_dirty=original['dirty'])
    with locked(directory, create=True) as location:
        save_source_list(location, state)
        save(location, state)
    return status(state)


def status(state):
    files = state['files']
    checked = sum(x['state'] == 'completed' for x in files.values())
    excluded = sum(x['state'] == 'excluded' for x in files.values())
    completed = checked + excluded
    active = [{'path': name, 'worker': x['owner']} for name, x in files.items() if x['owner']]
    blocked = [name for name, x in files.items() if x['state'] == 'blocked']
    pending = [name for name, x in files.items() if x['state'] == 'pending']
    total = len(files)
    action = '继续当前文件 read/record/rule/finish-file' if active else 'next 领取待审查文件' if pending else 'requeue 解决阻断' if blocked else '登记 repository-rule、validation，然后 verify'
    return {'standard_source': state.get('standard_source'), 'completed': completed, 'checked': checked, 'excluded': excluded, 'total': total, 'percent': round(completed / total * 100, 1) if total else 0.0,
            'source_list': str(Path(state['session']) / 'rust-source-list.json'),
            'scope_excluded': len(state['excluded_scope']),
            'active': active, 'blocked': len(blocked), 'pending': len(pending),
            'blocked_paths': blocked, 'pending_paths': pending,
            'execution_mode': 'parallel' if total > 20 else 'single',
            'recommended_workers': min(10, math.ceil(total / 20)) if total else 0,
            'next_action': action}


def current(state, worker):
    require(worker.strip(), 'worker 不能为空')
    for name, item in state['files'].items():
        if item['owner'] == worker:
            return name, item
    raise Invalid('worker 没有当前文件；先 next')


def file_action(state, item):
    if not item['read_complete']:
        return 'read'
    return 'rule' if set(item['rules']) != set(state['rules']) else 'finish-file'


def current_rules(state):
    ids, fingerprint = rules(state['rules_path'], state['rules_sources'][1:])
    require(ids == state['rules'] and fingerprint == state['rules_digest'], '规则文档已变更；先停止 worker、requeue，再 sync')


def unchanged(state, name, item):
    mode = '160000' if item['meta']['role'] == 'submodule' else None
    require(entry(state['repo'], name, mode) == item['meta'], f'{name} 已变更；先 requeue 后 sync')


def complete_read(item):
    offset = 0
    require(item['read_complete'] and item['records'], '全文阅读尚未确认')
    for record in item['records']:
        require(record['hash'] == item['meta']['hash'] and record['start'] == offset and record['end'] >= offset and record['note'].strip(), '阅读记录不连续或失效')
        offset = record['end']
    require(offset == item['meta']['chars'] and offset == item['offset'], '仍有未确认字符')


def evidence(args, state, validation=False):
    require(args.evidence.strip(), '证据不能为空')
    allowed = ('PASS', 'FAIL', 'N/A') if validation or state['mode'] == 'review' else ('PASS', 'FAIL', 'FIXED', 'N/A')
    require(args.status in allowed, '不允许的结论状态')
    return {'status': args.status, 'evidence': args.evidence}


def binding(state):
    return digest([state['head'], state['rules_digest'], {n: x['meta'] for n, x in state['files'].items()}])


def coverage(state):
    missing = []
    live, excluded = rust_scope(state['repo'])
    expected = {n: x['meta'] for n, x in state['files'].items()}
    ids, rule_digest = rules(state['rules_path'], state['rules_sources'][1:])
    if live != expected or excluded != state['excluded_scope'] or ids != state['rules'] or rule_digest != state['rules_digest']:
        missing.append('范围、文件内容或规则文档已漂移；停止 worker，requeue 后 sync')
    try:
        require_source_list(state)
    except Invalid as error:
        missing.append(str(error))
    if not expected:
        missing.append('空审查范围不能通过 verify')
    if expected and not any(x['state'] != 'excluded' for x in state['files'].values()):
        missing.append('全部范围均被排除，不能通过 verify')
    for name, item in state['files'].items():
        if item['state'] == 'excluded':
            if not item['reason'] or not excludable(item):
                missing.append(f'{name}: 无效范围排除')
            continue
        if item['state'] != 'completed':
            missing.append(f"{name}: {item['state']}，尚未完成")
        try:
            complete_read(item)
        except Invalid as error:
            missing.append(f'{name}: {error}')
        for rule in state['rules']:
            if rule not in item['rules']:
                missing.append(f'{name}: 缺少规则 {rule}')
    for rule in state['rules']:
        if rule not in state['repository_rules']:
            missing.append(f'repository-rule: 缺少 {rule}')
    required = FIX_VALIDATIONS if state['mode'] == 'fix' else REVIEW_VALIDATIONS
    for name in sorted(required):
        result = state['validations'].get(name)
        if result is None or result.get('binding') != binding(state):
            missing.append(f'validation: 缺少或失效 {name}')
    conclusions = [r for x in state['files'].values() for r in x['rules'].values()]
    conclusions += list(state['repository_rules'].values()) + list(state['validations'].values())
    passed = not missing and not any(r['status'] == 'FAIL' for r in conclusions)
    return {'coverage_complete': not missing, 'style_passed': passed, 'missing': missing,
            'next_action': missing[0] if missing else '审查完整；处理 FAIL' if not passed else '审查与验证记录完整'}


def dispatch(args, state):
    command = args.command
    if command in ('status', 'heartbeat'):
        result = status(state)
        if command == 'heartbeat':
            now = time.time()
            if args.record:
                state['last_report'] = now
                event(state, 'heartbeat-record')
            elapsed = None if state['last_report'] is None else max(0, now - state['last_report'])
            result.update(due=elapsed is None or elapsed >= 60, seconds_since_last_report=elapsed,
                          deadline=None if elapsed is None else state['last_report'] + 60)
        return result, 0
    if command == 'verify':
        result = coverage(state)
        return result, int(not result['coverage_complete'] or (args.require_passing and not result['style_passed']))
    if command == 'report':
        return report(state), 0
    if command == 'sync':
        require(not any(x['owner'] for x in state['files'].values()), 'active owner 存在；先停止 worker 并 requeue')
        new, excluded = rust_scope(state['repo'])
        ids, fingerprint = rules(state['rules_path'], state['rules_sources'][1:])
        reset = fingerprint != state['rules_digest'] or ids != state['rules']
        old = state['files']
        for name in set(old) | set(new):
            if name not in new or name not in old or reset or old[name]['meta'] != new[name]:
                event(state, 'sync-file', path=name, previous=old.get(name), replacement=new.get(name))
        state['files'] = {name: old[name] if name in old and not reset and old[name]['meta'] == meta else fresh(meta) for name, meta in new.items()}
        state['excluded_scope'] = excluded
        event(state, 'sync', previous_repository_rules=state['repository_rules'], previous_validations=state['validations'])
        state.update(rules=ids, rules_digest=fingerprint, repository_rules={}, validations={})
        return status(state), 0
    if command == 'refresh-file':
        require(state['mode'] == 'fix', '只有 fix 模式可在文件闭环内登记修正')
        name, item = current(state, args.worker)
        require(item['read_complete'], '先完成该文件全文阅读')
        require(any(result['status'] == 'FAIL' for result in item['rules'].values()),
                '当前文件没有待修复的 FAIL')
        require(args.evidence.strip(), '修正及单文件语法解析证据不能为空')
        live, excluded = rust_scope(state['repo'])
        require(excluded == state['excluded_scope'] and set(live) == set(state['files']),
                '修正期间文件范围发生变化；先停止 workers 并 requeue 后 sync')
        changed_elsewhere = [path for path in live if path != name and
                             live[path] != state['files'][path]['meta']]
        unexpected = [path for path in changed_elsewhere
                      if state['files'][path]['state'] != 'active' or
                      state['files'][path]['owner'] in (None, args.worker)]
        require(not unexpected,
                '未由其他活动 worker 持有的 Rust 文件发生变化：' + ', '.join(unexpected) +
                '；先停止相关 worker、requeue 后 sync')
        require(live[name] != item['meta'], '目标文件尚未发生可观察变化')
        previous_rules = item['rules'].copy()
        previous_meta = item['meta']
        owner = item['owner']
        item.clear()
        item.update(fresh(live[name]), state='active', owner=owner)
        state['repository_rules'] = {}
        state['validations'] = {}
        event(state, 'refresh-file', path=name, worker=args.worker,
              previous_meta=previous_meta, previous_rules=previous_rules,
              repair_evidence=args.evidence)
        return {'path': name, 'state': 'active', 'action': 'read', 'meta': live[name]}, 0
    if command == 'requeue':
        require(args.reason.strip(), '必须记录协调接管原因（先停止原 worker）')
        require(args.path in state['files'], '路径不在清单中')
        item = state['files'][args.path]
        require(item['state'] in ('active', 'blocked'), '只能重新排队 active 或 blocked 文件')
        event(state, 'requeue', path=args.path, previous_owner=item['owner'], reason=args.reason,
              coordination='调用者确认原 worker 已停止后再接管', previous_offer=item['offered'])
        item.update(state='pending', owner=None, offered=None, reason=None)
        return {'path': args.path, 'state': 'pending', 'action': 'next'}, 0
    if command == 'block':
        name, item = current(state, args.worker)
        require(args.reason.strip(), '阻断原因不能为空')
        event(state, 'block', path=name, worker=args.worker, reason=args.reason)
        item.update(state='blocked', owner=None, reason=args.reason, offered=None)
        return {'path': name, 'state': 'blocked', 'reason': args.reason}, 0
    current_rules(state)
    if command == 'next':
        require_source_list(state)
        require(args.worker.strip(), 'worker 不能为空')
        require(len(state['files']) <= 20 or args.worker.lower() not in ('main', 'coordinator'), '并行模式 main/coordinator 只能协调，必须分配 worker')
        for name, item in state['files'].items():
            if item['owner'] == args.worker:
                require(args.path is None or args.path == name,
                        f'{args.worker} 已持有 {name}；先完成或交还该文件')
                return {'path': name, 'state': 'active', 'action': file_action(state, item)}, 0
        if args.path is not None:
            require(args.path in state['files'], f'路径不在 Rust 源文件清单中：{args.path}')
            item = state['files'][args.path]
            require(item['state'] == 'pending' and item['owner'] is None,
                    f'{args.path} 当前由 {item["owner"] or item["state"]} 持有或不可领取')
            choices = [(args.path, item)]
        else:
            choices = [(name, item) for name, item in state['files'].items()
                       if item['state'] == 'pending']
        for name, item in choices:
            unchanged(state, name, item)
            item.update(state='active', owner=args.worker)
            event(state, 'next', path=name, worker=args.worker)
            return {'path': name, 'state': 'active', 'action': file_action(state, item), **item['meta']}, 0
        return {'path': None, 'state': 'unavailable', 'action': 'verify', **status(state)}, 0
    if command in ('repository-rule', 'validation'):
        require(all(x['state'] in ('completed', 'excluded') for x in state['files'].values()) and state['files'], '先完成全部文件')
        live, excluded = rust_scope(state['repo'])
        require(live == {n: x['meta'] for n, x in state['files'].items()} and excluded == state['excluded_scope'], '文件范围已变更；先 sync')
        result = evidence(args, state, validation=command == 'validation')
        if command == 'repository-rule':
            require(args.id in state['rules'], '未知规则 ID')
            state['repository_rules'][args.id] = result
            key = args.id
        else:
            require(args.name.strip(), '验证名称不能为空')
            require(state['mode'] != 'review' or args.name != 'alignment', '只读 review 模式不得运行 alignment')
            require(args.name not in (REVIEW_VALIDATIONS | {'compile'}) or args.status != 'N/A',
                    'mechanical/semantic/compile 不能 N/A')
            result['binding'] = binding(state)
            state['validations'][args.name] = result
            key = args.name
        event(state, command, id=key, result=result.copy())
        return result, 0
    name, item = current(state, args.worker)
    unchanged(state, name, item)
    if command == 'exclude':
        require(args.reason.strip(), '范围排除必须记录理由')
        require(excludable(item), '只能排除可识别的二进制资产、symlink 或 submodule；文本必须完整审查，无法判断的文件请 block')
        item.update(state='excluded', owner=None, reason=args.reason, offered=None)
        event(state, 'exclude', path=name, worker=args.worker, reason=args.reason, meta=item['meta'])
        return {'path': name, 'state': 'EXCLUDED', 'reason': args.reason}, 0
    if command == 'read':
        require(args.max_chars > 0, '--max-chars 必须大于零')
        require(item['meta']['chars'] is not None, f"{item['meta']['role']} 无法逐块读取；请 block 记录边界")
        require(not item['read_complete'], '全文已经确认；继续 rule')
        text = regular_bytes(Path(state['repo']) / name).decode('utf-8')
        require(digest(text.encode('utf-8')) == item['meta']['hash'], '读取期间文件变更；先 requeue 后 sync')
        start = item['offset']
        offered = item['offered']
        end = min(len(text), start + args.max_chars)
        if not offered or end < offered['end']:
            offered = {'start': start, 'end': end, 'token': 'block-' + secrets.token_urlsafe(24), 'hash': item['meta']['hash']}
            item['offered'] = offered
        end = offered['end']
        return {'path': name, 'hash': item['meta']['hash'], 'start': start, 'end': end,
                'start_line': text.count('\n', 0, start) + 1,
                'end_line': text.count('\n', 0, max(start, end - 1)) + 1,
                'total_chars': len(text), 'text': text[start:end],
                'token': offered['token'], 'footer': '块尾确认 token: ' + offered['token']}, 0
    if command == 'record':
        require(args.note.strip(), '阅读观察 note 不能为空')
        offered = item['offered']
        require(offered is not None and args.token == offered['token'], '无效、过期或未提供的块 token')
        require(offered['start'] == item['offset'] and offered['hash'] == item['meta']['hash'], '读取块失效')
        record = {**offered, 'note': args.note}
        item['records'].append(record)
        item.update(offset=offered['end'], read_complete=offered['end'] == item['meta']['chars'], offered=None)
        event(state, 'record', path=name, worker=args.worker, record=record)
        return {'path': name, 'offset': item['offset'], 'read_complete': item['read_complete']}, 0
    complete_read(item)
    if command == 'rule':
        require(args.id in state['rules'], '未知规则 ID')
        result = evidence(args, state)
        item['rules'][args.id] = result
        state['repository_rules'] = {}
        state['validations'] = {}
        event(state, 'rule', path=name, worker=args.worker, id=args.id, result=result.copy())
        return {'path': name, 'id': args.id, **result}, 0
    require(command == 'finish-file', '未知操作')
    require(set(item['rules']) == set(state['rules']), '尚有规则未审查')
    item.update(state='completed', owner=None)
    event(state, 'finish-file', path=name, worker=args.worker)
    return {'path': name, 'state': 'completed', **status(state)}, 0


def excludable(item):
    return item['meta']['role'] in ('symlink', 'symlink-boundary', 'submodule') or item['meta'].get('binary_asset', False)


def report(state):
    directory = Path(state['session'])
    progress = status(state)
    lines = ['# Rust 审查清单', '', f"仓库：{state['repo']}", f"原仓库：{state['source']}",
             f"HEAD：{state['head']}", f"模式：{state['mode']}", f"规则版本：{state['rules_digest']}",
             '规则来源：' + ', '.join(state['rules_sources']),
             '规则上游：' + json.dumps(state.get('standard_source'), ensure_ascii=False),
             f"Rust 源文件清单：{directory / 'rust-source-list.json'}；范围排除：{len(state['excluded_scope'])}",
             f"进度：{progress['completed']} / {progress['total']} ({progress['percent']:.1f}%)", '',
             '记录完整不证明理解或诚实。Markdown 为派生产物，禁止作为状态编辑入口。', '']
    for name, item in state['files'].items():
        lines.extend([f'## 文件 {json.dumps(name, ensure_ascii=False)}', '',
                      f"状态：{'EXCLUDED（仅界定边界，未读取审查）' if item['state'] == 'excluded' else item['state']}；角色：{item['meta']['role']}；哈希：{item['meta']['hash']}",
                      f"已确认字符：{item['offset']} / {item['meta']['chars']}；worker：{item['owner']}",
                      f"阻断：{item['reason'] or '无'}", ''])
        for rule in state['rules']:
            result = item['rules'].get(rule)
            lines.extend([f"### {rule}: {result['status'] if result else '待审查'}", '', result['evidence'] if result else '尚无证据', ''])
    for label, results in [('仓库规则', state['repository_rules']), ('验证', state['validations'])]:
        lines.extend([f'## {label}', ''])
        for name, result in results.items():
            lines.extend([f"### {name}: {result['status']}", '', result['evidence'], ''])
    lines.extend(['## 剩余范围', '', json.dumps(progress, ensure_ascii=False, indent=2)])
    command = shlex.join([sys.executable, str(Path(__file__).resolve().parents[1] / 'review-session.py')])
    session = shlex.quote(state['session'])
    resume = ['# 恢复审查', '', '从 state.json 恢复；禁止手改状态或重新初始化绕过检查。', '',
              f'执行模式：{progress["execution_mode"]}；建议 workers：{progress["recommended_workers"]}',
              '超过20个文件时 main/coordinator 仅协调；文件审查交给 worker，仓库聚合与实际 CI 交给 integration worker。',
              'worker 每30秒向协调者汇报；协调者每60秒发送用户 commentary 后执行 heartbeat --record。', '',
              f'{command} status --session {session} --human', f'{command} heartbeat --session {session}', '']
    for active in progress['active']:
        worker = shlex.quote(active['worker'])
        item = state['files'][active['path']]
        resume.append(f"当前 {active['worker']}：{active['path']}")
        if not item['read_complete']:
            resume.append(f'{command} read --session {session} --worker {worker}')
        else:
            missing_rules = [rule for rule in state['rules'] if rule not in item['rules']]
            if missing_rules:
                resume.append('逐条设置 REVIEW_STATUS 和 REVIEW_EVIDENCE 为真实结论与具体证据，再执行对应命令；不得批量 PASS。')
                for rule in missing_rules:
                    resume.append(f'{command} rule --session {session} --worker {worker} --id {shlex.quote(rule)} --status "$REVIEW_STATUS" --evidence "$REVIEW_EVIDENCE"')
            else:
                resume.append(f'{command} finish-file --session {session} --worker {worker}')
        resume.append('')
    for name in progress['blocked_paths']:
        resume.extend([f"阻断 {name}：{state['files'][name]['reason']}",
                       f"{command} requeue --session {session} --path {shlex.quote(name)} --reason '已停止原worker并解决阻断，记录具体依据'", ''])
    resume.append('待领取：' + json.dumps(progress['pending_paths'], ensure_ascii=False))
    if progress['active']:
        resume.append('先恢复并完成或释放上方 active owner；之后再按对应 worker 的派单路径使用 next --path。')
    elif progress['pending_paths'] and progress['execution_mode'] == 'parallel':
        resume.append('先核对每个 worker 的精确派单路径；由该 worker 对自己的路径执行 next --path PATH。会话未保存派单归属，不能把全局队首自动指派给 worker-1。')
    elif progress['pending_paths']:
        resume.append(f"{command} next --session {session} --worker main --path {shlex.quote(progress['pending_paths'][0])}")
    else:
        resume.append('当前没有 pending 文件；先检查 active/blocked 状态，不要重复领取。')
    resume.extend([f'{command} verify --session {session}', '', '不要把 next 无可领取误认为 verify 成功。'])
    atomic_write(directory / 'checklist.md', '\n'.join(lines).encode())
    atomic_write(directory / 'resume.md', '\n'.join(resume).encode())
    return {'checklist': str(directory / 'checklist.md'), 'resume': str(directory / 'resume.md'), **progress}


def main():
    try:
        args = parser().parse_args()
        if args.command == 'preflight':
            result, code = preflight(no_links(args.repo)), 0
        elif args.command == 'init':
            result, code = initialize(args), 0
        else:
            with locked(args.session) as directory:
                state = load(directory)
                refresh_standard(state)
                result, code = dispatch(args, state)
                if args.command not in ('status', 'verify', 'report') and not (args.command == 'heartbeat' and not args.record):
                    save(directory, state)
                    if args.command == 'sync':
                        save_source_list(directory, state)
        if args.command == 'status' and args.human:
            suffix = f"（已检查 {result['checked']}，边界排除 {result['excluded']}）" if result['excluded'] else ''
            print(f"已完成：{result['completed']} / {result['total']} 个文件，进度 {result['percent']:.1f}%" + suffix)
            print('当前文件：' + ('；'.join(f"{x['path']} ({x['worker']})" for x in result['active']) or '无'))
        else:
            print(json.dumps(result, ensure_ascii=True))
        return code
    except (Invalid, OSError, RuntimeError, ValueError, KeyError, TypeError, UnicodeError) as error:
        print(json.dumps({'error': str(error), 'next_action': '修正输入或恢复有效状态；内容变化需 requeue 后 sync'}, ensure_ascii=True))
        return 2

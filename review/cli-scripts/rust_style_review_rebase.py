"""Reconcile an old review with a newer committed HEAD before validation/writeback."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from rust_style_review_merge import (
    _apply_plan, _archive_conflict, _plan_path, changed_paths, git,
    regular_destination, status_paths, write_json,
)
from rust_style_review_state import capture_state, diff_states


def prepare_current_head(repo: Path, source: Path, source_head: str, target_head: str,
                         runtime: Path, approved: set[str], *, model: str | None,
                         env: dict, run_codex) -> tuple[Path, set[str]]:
    actual = set(changed_paths(source, source_head))
    if not actual.issubset(approved) or any(not path.endswith('.rs') for path in actual):
        raise RuntimeError('旧审查结果包含未核准路径或依赖输入，不能自动迁移')
    fingerprint = hashlib.sha256(json.dumps(capture_state(source, actual)['paths'],
                                           sort_keys=True).encode()).hexdigest()
    record_path = runtime / 'current-head-integration.json'
    if record_path.is_file():
        saved = json.loads(record_path.read_text())
        tree = Path(saved['tree'])
        if (saved.get('ready') and saved.get('head') == target_head
                and saved.get('source_head') == source_head
                and saved.get('source_fingerprint') == fingerprint):
            allowed = set(saved['approved_paths'])
            if (tree.parent != runtime or not re.fullmatch(r'current-head-[1-9][0-9]*', tree.name)
                    or tree.is_symlink()):
                raise RuntimeError(f'当前 HEAD 的迁移工作树含未核准状态：{tree}')
            if tree.is_dir():
                if (git(tree, 'rev-parse', 'HEAD').decode().strip() != target_head
                        or git(tree, 'diff', '--cached')
                        or not set(status_paths(tree)).issubset(allowed)):
                    raise RuntimeError(f'当前 HEAD 的迁移工作树含未核准状态：{tree}')
                return tree, allowed
    number = 1
    while ((runtime / f'current-head-{number}').exists()
           or (runtime / 'logs' / f'current-head-{number}').exists()):
        number += 1
    tree = runtime / f'current-head-{number}'
    git(repo, 'worktree', 'add', '--detach', str(tree), target_head)
    directory = runtime / 'logs' / tree.name
    directory.mkdir(parents=True)
    record = {'tree': str(tree), 'head': target_head, 'source_head': source_head,
              'source_fingerprint': fingerprint, 'ready': False, 'approved_paths': sorted(actual)}
    write_json(record_path, record)
    plan, conflicts = [], []
    for path in sorted(actual):
        if not regular_destination(tree, path) or not regular_destination(source, path):
            raise RuntimeError(f'不能安全迁移路径：{path}')
        try:
            version, decision = _plan_path(tree, source, source_head, path, directory)
            plan.append((path, version, decision))
        except (ValueError, RuntimeError) as error:
            conflicts.append(path)
            _archive_conflict(directory, path, tree, source, source_head, str(error))
    _apply_plan(tree, plan)
    if conflicts:
        if run_codex is None:
            raise RuntimeError(f'需要解决当前 HEAD 的三方合并冲突：{conflicts}；现场：{tree}')
        output = directory / 'resolved.json'
        command = ['codex', 'exec', '--ephemeral', '-C', str(tree), '--output-schema',
                   str(Path(__file__).parent / 'config/rust-style/shared-path-resolution.schema.json'),
                   '--output-last-message', str(output)]
        if model:
            command.extend(['--model', model])
        command.append('-')
        prompt = (f'将旧 Rust 风格审查结果合并到当前 HEAD {target_head}。'
                  '必须保留当前 HEAD 的功能和公共 API（包括新的依赖接口迁移），只结合旧审查的风格修正。'
                  f'只允许修改这些冲突路径：{conflicts}。\n'
                  f'每个路径的 base（旧基线）、integration（当前 HEAD）、worker（旧审查结果）'
                  f'及 metadata.json 已保存在 {directory / "conflicts"} 下。请逐项阅读三份版本，'
                  '不要把旧版本整文件覆盖到新版本。非冲突路径已三方合并。'
                  '不得修改 Cargo.toml、Cargo.lock、暂存区或 HEAD，不执行 git add/commit/push。'
                  '不要执行项目脚本；完成后由调度器在当前 HEAD 上重新验证。'
                  '返回 resolved_paths，每个冲突路径给出保留新功能并合入风格修正的具体证据。')
        before = capture_state(tree)
        outcome = run_codex(command, directory / 'resolution.log', prompt, env)
        if outcome.returncode:
            raise RuntimeError(f'当前 HEAD 三方合并会话失败；现场：{tree}')
        changes = diff_states(before, capture_state(tree, before['paths']))
        if set(changes) - set(conflicts):
            raise RuntimeError(f'冲突修复修改了范围外路径或依赖输入：{sorted(set(changes) - set(conflicts))}')
        result = json.loads(output.read_text())
        resolved = result.get('resolved_paths', [])
        if (len(resolved) != len(conflicts) or {item.get('path') for item in resolved} != set(conflicts)
                or any(not isinstance(item.get('evidence'), str) or not item['evidence'].strip()
                       for item in resolved)):
            raise RuntimeError(f'当前 HEAD 的冲突解决记录不完整：{output}')
    for path in actual:
        target = tree / path
        if target.is_file() and re.search(rb'^(?:<{7}|={7}|>{7})(?: |$)', target.read_bytes(), re.M):
            raise RuntimeError(f'迁移结果仍有冲突标记：{path}')
    allowed = set(changed_paths(tree, target_head))
    if not allowed.issubset(actual):
        raise RuntimeError(f'迁移修改了未核准路径：{sorted(allowed - actual)}')
    record.update(ready=True, approved_paths=sorted(allowed))
    write_json(record_path, record)
    print(f'旧审查已迁移到当前 HEAD {target_head[:12]}；改动 {len(allowed)} 个路径；'
          f'三方冲突 {len(conflicts)} 个；工作树：{tree}', flush=True)
    return tree, allowed

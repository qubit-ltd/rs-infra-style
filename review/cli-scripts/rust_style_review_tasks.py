"""Normalize task identities across pending, skipped and failed checkpoints."""
from __future__ import annotations

import json
from pathlib import Path

from rust_style_review_paths import resolve_task


def _resume_deleted_task(tree, worker, path):
    """Reschedule every surviving task edit instead of guessing a modified rename."""
    if path not in worker['pending'] and path not in worker.get('errors', {}):
        return False
    if (tree / path).exists():
        return False
    from rust_style_review_state import capture_state, diff_states
    from rust_style_review_merge import regular_destination
    logs = tree.parent / 'logs' / tree.name / 'v3'
    for journal in sorted(logs.glob('task-*.before.json'), reverse=True):
        if not regular_destination(tree.parent, journal.relative_to(tree.parent).as_posix()):
            continue
        task = json.loads(journal.read_text())
        if task.get('main_file') != path:
            continue
        accepted = journal.with_name(journal.name.replace('.before.json', '.accepted.json'))
        if task.get('mode') != 'fix':
            return False
        before = task['before']
        if before['paths'].get(path, {}).get('kind') != 'file':
            return False
        after = capture_state(tree)
        before = dict(before, paths={p: c for p, c in before['paths'].items()
                                     if not p.startswith('.codex/')})
        after['paths'] = {p: c for p, c in after['paths'].items() if not p.startswith('.codex/')}
        changes = diff_states(before, after)
        if changes.get(path, {}).get('after', {}).get('kind') != 'absent':
            return False
        owned = {p: c for p, c in changes.items() if p.endswith('.rs')
                 and not p.startswith(('.codex/', '.infra/'))}
        if accepted.exists():
            # A completed task can move and edit its own main file, after which
            # stale pending entries must revisit the recorded surviving edits.
            # Limit recovery to paths actually accepted for this task.
            result = json.loads(accepted.read_text())
            reported = {item['path'] for item in result.get('changed_paths', [])}
            if path not in reported:
                return False
            owned = {p: c for p, c in owned.items() if p in reported}
        targets = sorted(p for p, c in owned.items() if c['after']['kind'] == 'file'
                         and regular_destination(tree, p))
        if not targets:
            return False
        worker['pending'] = list(dict.fromkeys([p for p in worker['pending'] if p != path] + targets))
        worker.setdefault('skipped', []).append(path)
        worker.setdefault('approved', []).extend(p for p in owned if p not in worker.get('approved', []))
        worker['errors'].pop(path, None)
        worker.get('findings', {}).pop(path, None)
        worker.setdefault('task_history', []).append({
            'original': path, 'transition': 'interrupted-deletion',
            'rescheduled': targets, 'journal': str(journal)})
        print(f'  {tree.name} 恢复中断迁移：{path}；重新审查实际改动：{targets}', flush=True)
        return True
    return False


def reconcile_tasks(session, worker):
    """Requeue verified moves even when an old scheduler already skipped them."""
    tree = Path(worker['tree'])
    candidates = list(dict.fromkeys([
        *worker['pending'],
        *worker.get('skipped', [])]))
    retired = {item['original'] for item in worker.get('task_history', [])
               if item.get('transition') == 'interrupted-deletion'}
    candidates = [p for p in candidates if p not in retired or (tree / p).exists()]
    changed = False
    for path in list(candidates):
        if _resume_deleted_task(tree, worker, path):
            candidates.remove(path)
            changed = True
    current = session.get('repair_coordinator', {}).get('current', {})
    base_tree = (Path(current['base_tree'])
                 if any(item.get('tree') == str(tree) for item in current.get('workers', []))
                 else None)
    resolutions = [(path, resolve_task(tree, path, base_tree=base_tree)) for path in candidates]
    for original, resolved in resolutions:
        if resolved == original and original not in worker.get('skipped', []):
            continue
        if resolved is None:
            newly_skipped = original in worker['pending']
            if not newly_skipped and original not in worker.get('errors', {}):
                continue
            worker['pending'] = [item for item in worker['pending'] if item != original]
            worker['skipped'] = list(dict.fromkeys([*worker.get('skipped', []), original]))
            worker.setdefault('task_history', []).append({
                'original': original, 'resolved': None, 'transition': 'deleted',
                'previous_error': worker.get('errors', {}).pop(original, None)})
            worker.get('findings', {}).pop(original, None)
            if newly_skipped:
                print(f'  {tree.name} 跳过已删除或移动：{original}', flush=True)
            changed = True
            continue
        worker.setdefault('task_history', []).append({
            'original': original, 'resolved': resolved,
            'transition': 'reappeared' if original == resolved else 'moved',
            'previous_error': worker['errors'].pop(original, None)})
        if original != resolved:
            worker.setdefault('path_aliases', {})[original] = resolved
        worker['pending'] = list(dict.fromkeys([
            *(resolved if item == original else item for item in worker['pending']), resolved]))
        worker['skipped'] = [item for item in worker.get('skipped', []) if item != original]
        if original == resolved:
            changed = True
            continue
        for field in ('findings', 'inputs', 'last_results', 'no_progress', 'requeued_by', 'org_repairs',
                      'execution_failures', 'execution_attempts'):
            if original in worker.get(field, {}):
                worker[field][resolved] = worker[field].pop(original)
        for field in ('task_attempts', 'task_refresh_allowance', 'task_retry_allowance', 'task_retry_epochs'):
            values = session.setdefault(field, {})
            if original in values:
                values[resolved] = max(values.get(resolved, 0), values.pop(original))
        for field in ('task_states', 'task_contracts'):
            values = session.setdefault(field, {})
            if original in values:
                values[resolved] = list(dict.fromkeys(values.get(resolved, []) + values.pop(original)))
        for entry in session.get('task_retry_history', []):
            if entry['path'] == original:
                entry.setdefault('original_path', original)
                entry['path'] = resolved
        print(f'  {tree.name} 任务纯移动：{original} → {resolved}', flush=True)
        changed = True
    return changed

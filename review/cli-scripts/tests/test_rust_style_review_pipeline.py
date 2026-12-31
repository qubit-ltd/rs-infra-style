"""Style-only scheduling and legacy checkpoints, without invoking a real review."""
import json
import io
from contextlib import redirect_stdout
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_pipeline as pipeline


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.PIPE)


class PipelineTests(unittest.TestCase):
    def test_first_integrated_assessment_is_granted_once_after_prior_budget(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        path = 'src/lib.rs'
        finding = {'id': 'ORG-001', 'path': path, 'evidence': 'unresolved'}
        worker.update(pending=[path], done=[], inputs={}, findings={path: [finding]},
                      errors={path: '续审未收敛：old'})
        session.update(task_attempt_limit=4, task_attempts={path: 4},
                       repair_coordinator={'current': {'workers': [worker],
                                                       'base_tree': str(self.worker)}})
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [finding], 'findings': [finding]}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(review.call_count, 1)
        self.assertEqual(session['task_attempts'][path], 5)
        self.assertEqual(session['repair_coordinator']['current']['first_assessments'], [path])

    def test_explicit_blocked_retry_preserves_history_and_is_idempotent(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        path = 'src/lib.rs'
        finding = {'id': 'ORG-001', 'path': path, 'evidence': 'types remain'}
        worker.update(pending=[path], done=[], inputs={}, findings={path: [finding]},
                      errors={path: '续审未收敛：old'})
        session.update(task_attempt_limit=4, task_attempts={path: 4},
                       task_states={path: ['old-signature']})
        self.assertEqual(pipeline.retry_blocked(session, 'corrected split prompt'), [path])
        self.assertEqual(session['task_attempts'][path], 4)
        self.assertEqual(session['task_states'][path], ['old-signature'])
        self.assertEqual(pipeline.retry_blocked(session, 'corrected split prompt'), [])
        def add_comment(*args, **kwargs):
            source = self.worker / path
            source.write_text(source.read_text() + '// unrelated documentation edit\n')
            return {'inputs': {}, 'changes': {path: {}}, 'unresolved': [finding],
                    'org_targets': [{'symbol': 'Process', 'source': path, 'owner': 'src/process.rs',
                                     'module_entry': path, 'status': 'PENDING'}],
                    'org_moves': []}
        with patch.object(pipeline, 'review_one', side_effect=add_comment) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            (self.worker / 'src/other.rs').write_text('pub struct Other;\n')
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        # Allow one targeted follow-up, then keep unrelated edits from reopening it.
        self.assertEqual(review.call_count, 2)
        self.assertIn('前一轮已定位目标', review.call_args.kwargs['repair_findings'][-1]['evidence'])
        self.assertIn('Process → src/process.rs', worker['errors'][path])
        self.assertEqual(session['task_attempts'][path], 6)
        self.assertEqual(len(session['task_retry_history']), 1)

    def test_explicit_retry_still_exhausts_after_one_finite_batch(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        path = 'src/lib.rs'
        finding = {'id': 'DOC-002', 'path': path, 'evidence': 'remaining docs'}
        worker.update(pending=[path], done=[], inputs={}, findings={path: [finding]},
                      errors={path: '续审未收敛：old'})
        session.update(task_attempt_limit=4, task_attempts={path: 4})
        pipeline.retry_blocked(session, 'fixed prompt')
        calls = []
        def repair(*args, **kwargs):
            calls.append(path)
            source = self.worker / path
            source.write_text(source.read_text() + '// real progress\n')
            return {'inputs': {}, 'changes': {path: {}},
                    'unresolved': [finding], 'findings': [finding]}
        with patch.object(pipeline, 'review_one', side_effect=repair):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(len(calls), 4)
        self.assertEqual(session['task_attempts'][path], 8)
        self.assertIn(path, worker['errors'])
        self.assertEqual(pipeline.retry_blocked(session, 'fixed prompt'), [])

    def test_org_migration_is_followed_by_full_review_with_deferred_findings(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        path = 'src/lib.rs'
        org = {'id': 'ORG-001', 'path': path, 'evidence': 'Process remains'}
        docs = {'id': 'DOC-002', 'path': path, 'evidence': 'Docs missing'}
        worker.update(pending=[path], done=[], findings={path: [org, docs]})
        moved = {'symbol': 'Process', 'source': path, 'owner': 'src/process.rs',
                 'module_entry': path, 'status': 'MOVED'}
        with patch.object(pipeline, 'review_one', side_effect=[
                {'inputs': {}, 'changes': {}, 'unresolved': [], 'org_targets': [moved],
                 'org_moves': [moved]},
                RuntimeError('full review interrupted')]) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertTrue(review.call_args_list[0].kwargs['org_repair'])
        self.assertEqual(review.call_args_list[0].kwargs['repair_findings'], [org])
        self.assertFalse(review.call_args_list[1].kwargs.get('org_repair'))
        self.assertEqual(review.call_args_list[1].kwargs['repair_findings'], [docs])
        self.assertEqual(review.call_args_list[1].kwargs['org_review_targets'], [moved])
        self.assertEqual(worker['pending'], [path])
        self.assertEqual(worker['org_repairs'][path]['phase'], 'full_review')
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': []}) as resumed:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertFalse(resumed.call_args.kwargs.get('org_repair'))
        self.assertEqual(worker['done'], [path])

    def test_explicit_retry_includes_current_mechanical_round_workers(self):
        path = 'src/commit.rs'
        session = {'workers': [], 'repair_coordinator': {'current': {'workers': [
            {'tree': '/tmp/worker-8', 'pending': [path],
             'errors': {path: '续审未收敛：old'}}]}},
            'task_attempts': {path: 4}, 'task_attempt_limit': 4}
        self.assertEqual(pipeline.retry_blocked(session, 'fix round recovery'), [path])
        self.assertEqual(session['task_retry_allowance'][path], 4)
        self.assertEqual(pipeline.retry_blocked(session, 'fix round recovery'), [])

    def test_explicit_retry_ignores_completed_and_execution_failures(self):
        session = {'workers': [{'pending': ['src/fail.rs'], 'done': ['src/done.rs'],
                   'errors': {'src/fail.rs': '审查 agent 退出 1',
                              'src/done.rs': '续审未收敛：old'}}]}
        self.assertEqual(pipeline.retry_blocked(session, 'fixed prompt'), [])
        with self.assertRaises(ValueError):
            pipeline.retry_blocked(session, '  ')

    def test_disappeared_machine_error_with_semantic_coverage_gets_one_review(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        path = 'src/lib.rs'
        finding = {'id': 'DOC-003', 'path': path, 'evidence': '[documentation-attribute-order] old'}
        worker.update(pending=[path], done=[], inputs={}, findings={path: [finding]},
                      errors={path: '续审未收敛：src/lib.rs；old'})
        session['task_attempts'] = {path: 4}
        self.machine.return_value = {'diagnostics': [], 'blocked': [], 'coverage': [
            {'path': path, 'rule_id': 'DOC-003', 'check_id': 'documentation-attribute-order',
             'status': 'needs_semantic_review'}]}
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [finding], 'findings': [finding]}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
        self.assertEqual(worker['findings'][path], [finding])

    def test_exhausted_missing_dependency_report_gets_one_revalidation(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        missing = '.codex/rust-style-dependencies/qubit-io-1/abc/src/missing.rs'
        logs = self.run / 'logs' / self.worker.name / 'v3'
        logs.mkdir(parents=True, exist_ok=True)
        artifact = logs / 'task-0001.json'
        finding = {'id': 'ATTR-001-context', 'path': missing, 'evidence': '无法读取该路径'}
        artifact.write_text(json.dumps({'main_file': 'src/lib.rs', 'unresolved': [finding]}))
        artifact.with_suffix('.log').write_text('使用过期依赖上下文；旧路径仅用于诊断 ' + missing)
        worker.update(pending=['src/lib.rs'], done=[], inputs={},
                      findings={'src/lib.rs': [finding]},
                      errors={'src/lib.rs': '续审未收敛：src/lib.rs；old'},
                      last_results={'src/lib.rs': str(artifact)})
        session['task_attempts'] = {'src/lib.rs': 4}
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [finding], 'findings': [finding]}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
        self.assertEqual(session['task_attempts']['src/lib.rs'], 5)

    def test_exhausted_inline_test_migration_gets_only_one_targeted_retry(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        path = 'src/lib.rs'
        finding = {'id': 'TEST-001', 'path': path, 'evidence': 'A crate contract test is still inline'}
        worker.update(pending=[path], done=[], inputs={}, findings={path: [finding]},
                      errors={path: '续审未收敛：原调用额度已用尽'})
        session.update(task_attempt_limit=4, task_attempts={path: 4})
        source = self.worker / path
        source.write_text('#[test]\nfn test_contract() {}\n')
        logs = self.run / 'logs' / self.worker.name / 'v3'
        logs.mkdir(parents=True, exist_ok=True)

        def record_attempt(number, line):
            (logs / f'task-{number:04d}.accepted.json').write_text(json.dumps({
                'main_file': path, 'mode': 'fix', 'findings': [finding],
                'inputs': pipeline.fingerprint(self.worker, [path]),
                'inline_tests': [{'path': path, 'function': 'test_contract', 'line': line,
                                  'conclusion': 'MOVE_TO_SRC_TESTS',
                                  'access_boundary_evidence': 'crate contract'}]}))

        record_attempt(4, 2)

        def unrelated_edit(*args, **kwargs):
            source.write_text('// unrelated edit\n' + source.read_text())
            record_attempt(5, 3)
            return {'inputs': {}, 'changes': {path: {}}, 'unresolved': [finding]}

        with patch.object(pipeline, 'review_one', side_effect=unrelated_edit) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            saved = pipeline.load_session(self.run)
            pipeline._worker(saved, saved['workers'][0], self.run, threading.Lock(), None, None, 'fix')
        review.assert_called_once()
        self.assertEqual(saved['task_attempts'][path], 5)
        self.assertEqual(saved['workers'][0]['pending'], [path])

    def test_worker_resolves_moved_pending_main_before_scan(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        session['task_attempts'] = {'src/lib.rs': 1}
        (self.worker / 'src/lib.rs').rename(self.worker / 'src/new.rs')
        with patch.object(pipeline, 'review_one', side_effect=RuntimeError('stop after mapping')) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(worker['pending'], ['src/new.rs'])
        self.assertEqual(worker['path_aliases'], {'src/lib.rs': 'src/new.rs'})
        self.assertEqual(review.call_args.args[1], 'src/new.rs')
        self.assertEqual(session['task_attempts'], {'src/new.rs': 2})

    def test_skipped_move_with_old_error_is_requeued_before_early_return(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=[], done=[], skipped=['src/lib.rs'],
                      errors={'src/lib.rs': '审查报告校正达到重试上限'})
        (self.worker / 'src/lib.rs').rename(self.worker / 'src/new.rs')
        with patch.object(pipeline, 'review_one', side_effect=RuntimeError('stop after mapping')) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(review.call_args.args[1], 'src/new.rs')
        self.assertNotIn('src/lib.rs', worker['errors'])
        self.assertNotIn('src/lib.rs', worker['skipped'])
        self.assertEqual(worker['task_history'][-1]['previous_error'], '审查报告校正达到重试上限')

    def test_resolved_machine_scope_receives_one_revalidation_without_source_changes(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        finding = {'id': 'TEST-003', 'path': 'src/lib.rs', 'evidence': '[test-file-name@src/lib.rs:1:1] old conflict'}
        worker.update(pending=['src/lib.rs'], done=[], inputs={}, findings={'src/lib.rs': [finding]},
                      errors={'src/lib.rs': '风格修复无进展：src/lib.rs；old conflict'})
        session['task_attempts'] = {'src/lib.rs': 4}
        self.machine.return_value = {'diagnostics': [], 'blocked': [], 'coverage': [
            {'path': 'src/lib.rs', 'rule_id': 'TEST-003', 'check_id': 'rule-coverage', 'status': 'not_applicable'}]}
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [finding], 'findings': [finding]}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
        self.assertEqual(session['task_attempts']['src/lib.rs'], 5)

    def test_provider_failure_preserves_semantic_budget_and_records_execution_attempt(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        def rejected(command, log, prompt, env):
            log.write_text('ERROR: Invalid prompt: your prompt was flagged as potentially violating our usage policy.')
            return subprocess.CompletedProcess(command, 1)
        with patch.object(pipeline, 'run_codex', side_effect=rejected):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(session['task_attempts']['src/lib.rs'], 0)
        self.assertEqual(worker['execution_failures']['src/lib.rs']['kind'], 'provider_rejection')
        self.assertEqual(worker['execution_attempts']['src/lib.rs'], 1)
        self.assertEqual(worker['pending'], ['src/lib.rs'])

    def test_exhausted_coverage_task_revalidates_when_prior_report_omitted_policy(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        source = self.worker / 'src/lib.rs'
        source.write_text('// qubit-style: allow coverage-cfg\n#[cfg(coverage)]\npub fn hook() {}\n')
        config = self.worker / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n[[exceptions]]\nrule="coverage-cfg"\npath="src/lib.rs"\nreason="Reviewed hook"\n')
        report = self.run / 'previous-report.json'
        report.write_text(json.dumps({'main_file': 'src/lib.rs', 'read_paths': ['src/lib.rs']}))
        worker.update(pending=['src/lib.rs'], done=[], inputs={},
            findings={'src/lib.rs': [{'id': 'ATTR-003', 'evidence': 'allowlist missing'}]},
            errors={'src/lib.rs': '续审未收敛：src/lib.rs；old missing policy'},
            last_results={'src/lib.rs': str(report)})
        session['task_attempts'] = {'src/lib.rs': 4}
        original = config.read_bytes()
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            review.assert_called_once()
        self.assertEqual(worker['pending'], [])
        self.assertEqual(worker['errors'], {})
        self.assertEqual(session['task_attempts']['src/lib.rs'], 5)
        self.assertEqual(config.read_bytes(), original)

    def test_pending_move_created_by_prior_task_is_reviewed_in_same_worker(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        (self.worker / 'src/other.rs').write_text('pub fn other() {}\n')
        worker.update(pending=['src/other.rs', 'src/lib.rs'], done=[], inputs={}, findings={}, errors={})
        calls = []
        def review(tree, path, *args, **kwargs):
            calls.append(path)
            changes = {}
            if path == 'src/other.rs':
                (tree / 'src/lib.rs').rename(tree / 'src/moved.rs')
                changes = {'src/lib.rs': {'change': 'MOVED_FROM'}, 'src/moved.rs': {'change': 'MOVED_TO'}}
            return {'inputs': pipeline.fingerprint(tree, [path]), 'changes': changes,
                    'unresolved': [], 'findings': []}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(calls, ['src/other.rs', 'src/moved.rs'])
        self.assertEqual(worker.get('skipped', []), [])
        self.assertEqual(worker['errors'], {})

    def test_reconciliation_failure_checkpoint_uses_coordinator_lock(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=[], done=[], skipped=['src/lib.rs'], errors={'src/lib.rs': 'old failure'})
        (self.worker / 'src/lib.rs').rename(self.worker / 'src/a.rs')
        (self.worker / 'src/b.rs').write_bytes((self.worker / 'src/a.rs').read_bytes())
        lock = threading.Lock()
        def save(*args):
            self.assertTrue(lock.locked())
        with patch.object(pipeline, 'save_session', side_effect=save):
            pipeline._worker(session, worker, self.run, lock, None, None, 'fix')
        self.assertIn('<task-reconciliation>', worker['errors'])
        self.assertEqual(worker['skipped'], ['src/lib.rs'])

    def test_legacy_provider_failure_refunds_one_attempt_exactly_once(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        log = self.run / 'logs/worker-1/v3/task-0001.log'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text('ERROR: Invalid prompt: your prompt was flagged as potentially violating our usage policy.')
        log.with_suffix('.before.json').write_text(json.dumps({'main_file': 'src/lib.rs'}))
        worker.update(pending=['src/lib.rs'], done=[], inputs={}, findings={},
                      errors={'src/lib.rs': f'审查 agent 退出 1；现场与日志保留：{log}'})
        session['task_attempts'] = {'src/lib.rs': 4}
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
        self.assertEqual(session['task_attempts']['src/lib.rs'], 4)
        self.assertEqual(len(worker['execution_failure_migrations']), 1)
        self.assertEqual(worker['execution_attempts']['src/lib.rs'], 1)

    def test_unrelated_revalidation_contract_keeps_existing_identity(self):
        import hashlib
        from rust_style_review_contract import CONTEXT_PROTOCOL, project_context, revalidation_contract
        worker = {'errors': {}, 'findings': {}}
        context = project_context(self.worker, 'src/lib.rs')
        previous = hashlib.sha256(json.dumps(
            [CONTEXT_PROTOCOL, context['identity'], []], sort_keys=True).encode()).hexdigest()
        self.assertEqual(revalidation_contract(self.worker, 'src/lib.rs', worker, {}), (previous, False))

    def test_verified_policy_companion_revalidates_exhausted_legacy_scope_failure_once(self):
        import threading
        import rust_style_review_state as review_state
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        policy = '.infra/style/exceptions.toml'
        config = self.worker / policy
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n[[exceptions]]\nrule="coverage-cfg"\npath="src/lib.rs"\nreason="Reviewed policy"\n')
        before = review_state.capture_state(self.worker, [policy])
        original = config.read_bytes()
        (self.worker / 'src/lib.rs').rename(self.worker / 'src/new.rs')
        config.write_text(config.read_text().replace('src/lib.rs', 'src/new.rs'))
        logs = self.run / 'logs/worker-1/v3'
        logs.mkdir(parents=True, exist_ok=True)
        snapshots = logs / 'source-snapshots'
        snapshots.mkdir()
        (snapshots / (before['paths'][policy]['digest'] + '.bin')).write_bytes(original)
        result = self.result()
        result.update(main_file='src/new.rs', read_paths=['src/new.rs', policy], changed_paths=[
            {'path': 'src/lib.rs', 'change': 'MOVED_FROM', 'reason': 'move'},
            {'path': 'src/new.rs', 'change': 'MOVED_TO', 'reason': 'move'},
            {'path': policy, 'change': 'MODIFIED', 'reason': 'follow move'}])
        (logs / 'task-0001.json').write_text(json.dumps(result))
        (logs / 'task-0001.before.json').write_text(json.dumps({'main_file': 'src/new.rs', 'before': before}))
        worker.update(pending=['src/new.rs'], done=[], inputs={}, findings={},
            errors={'src/new.rs': f"风格任务修改了非 Rust 文件或缺少配套 Rust 改动：['{policy}']"})
        session['task_attempts'] = {'src/new.rs': 4}
        from rust_style_review_contract import revalidation_contract
        valid_policy = config.read_text()
        config.write_text(valid_policy.replace('Reviewed policy', 'Unreviewed policy'))
        self.assertFalse(revalidation_contract(self.worker, 'src/new.rs', worker, {})[1])
        config.write_text(valid_policy)
        result['read_paths'].remove(policy)
        (logs / 'task-0001.json').write_text(json.dumps(result))
        self.assertFalse(revalidation_contract(self.worker, 'src/new.rs', worker, {})[1])
        result['read_paths'].append(policy)
        (logs / 'task-0001.json').write_text(json.dumps(result))
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
        self.assertEqual(session['task_attempts']['src/new.rs'], 5)
        self.assertEqual(worker['pending'], [])

    def test_verified_policy_companion_failed_revalidation_cannot_replenish_budget(self):
        import threading
        import rust_style_review_state as review_state
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        policy = '.infra/style/exceptions.toml'
        config = self.worker / policy
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n[[exceptions]]\nrule="coverage-cfg"\npath="src/lib.rs"\nreason="Reviewed policy"\n')
        before = review_state.capture_state(self.worker, [policy])
        original = config.read_bytes()
        (self.worker / 'src/lib.rs').rename(self.worker / 'src/new.rs')
        config.write_text(config.read_text().replace('src/lib.rs', 'src/new.rs'))
        logs = self.run / 'logs/worker-1/v3'
        logs.mkdir(parents=True, exist_ok=True)
        snapshots = logs / 'source-snapshots'
        snapshots.mkdir()
        (snapshots / (before['paths'][policy]['digest'] + '.bin')).write_bytes(original)
        result = self.result()
        result.update(main_file='src/new.rs', read_paths=['src/new.rs', policy], changed_paths=[
            {'path': 'src/lib.rs', 'change': 'MOVED_FROM', 'reason': 'move'},
            {'path': 'src/new.rs', 'change': 'MOVED_TO', 'reason': 'move'},
            {'path': policy, 'change': 'MODIFIED', 'reason': 'follow move'}])
        (logs / 'task-0001.json').write_text(json.dumps(result))
        (logs / 'task-0001.before.json').write_text(json.dumps({'main_file': 'src/new.rs', 'before': before}))
        worker.update(pending=['src/new.rs'], done=[], inputs={}, findings={},
            errors={'src/new.rs': f"风格任务修改了非 Rust 文件或缺少配套 Rust 改动：['{policy}']"})
        session['task_attempts'] = {'src/new.rs': 4}
        from rust_style_review_contract import revalidation_contract
        valid_policy = config.read_text()
        config.write_text(valid_policy.replace('Reviewed policy', 'Unreviewed policy'))
        self.assertFalse(revalidation_contract(self.worker, 'src/new.rs', worker, {})[1])
        config.write_text(valid_policy)
        result['read_paths'].remove(policy)
        (logs / 'task-0001.json').write_text(json.dumps(result))
        self.assertFalse(revalidation_contract(self.worker, 'src/new.rs', worker, {})[1])
        result['read_paths'].append(policy)
        (logs / 'task-0001.json').write_text(json.dumps(result))
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': [{'id': 'ATTR-003', 'path': 'src/new.rs',
                    'evidence': 'still unresolved'}]}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
        self.assertEqual(session['task_attempts']['src/new.rs'], 5)
        self.assertEqual(worker['pending'], ['src/new.rs'])
        self.assertEqual(len(worker['contract_revalidations']), 1)

    def test_startup_displays_and_passes_selected_model_on_resume(self):
        self.legacy(self.result())
        for options, expected in [
                ([], 'gpt-6-luna'),
                (['--model', 'gpt-6.1-sol'], 'gpt-6.1-sol')]:
            with self.subTest(options=options):
                output = io.StringIO()
                with patch.object(pipeline, 'execute_session', return_value=0) as execute, redirect_stdout(output):
                    self.assertEqual(pipeline.main(['--resume', str(self.run), *options]), 0)
                self.assertEqual(execute.call_args.kwargs['model'], expected)
                self.assertIn(f'审查模型：{expected}', output.getvalue())

    def test_model_is_displayed_before_standards_preflight(self):
        output = io.StringIO()
        with patch.object(pipeline.standard_source, 'prepare', side_effect=RuntimeError('preflight failed')):
            with redirect_stdout(output), self.assertRaisesRegex(RuntimeError, 'preflight failed'):
                pipeline.main(['--dry-run', str(self.repo)])
        self.assertIn('审查模型：gpt-6-luna', output.getvalue())

    def test_resume_inherits_proxy_environment_unless_explicitly_overridden(self):
        session = {'repo': str(self.repo), 'integration': str(self.integration),
                   'workers': [], 'phase': 'review', 'org_repair_policy': pipeline.ORG_REPAIR_POLICY}
        cursor = self.run / '.cursor'
        cursor.mkdir()
        (cursor / 'cli-proxy.json').write_text(json.dumps({
            'proxy': {'enabled': True, 'url': 'http://cursor.example:8080'},
        }))
        current = 'http://shell.example:8080'
        for options, expected in [
                ([], current),
                (['--proxy'], 'http://cursor.example:8080'),
                (['--no-proxy'], None)]:
            with self.subTest(options=options), \
                 patch.dict(os.environ, {'HTTPS_PROXY': current}), \
                 patch.object(Path, 'home', return_value=self.run), \
                 patch.object(pipeline.standard_source, 'prepare'), \
                 patch.object(pipeline, 'load_session', return_value=session), \
                 patch.object(pipeline, 'execute_session', return_value=0) as execute, \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(pipeline.main(['--resume', str(self.run), *options]), 0)
                self.assertEqual(execute.call_args.kwargs['env'].get('HTTPS_PROXY'), expected)

    def test_failed_review_does_not_enqueue_new_dependency_context_sources(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        context_source = '.codex/rust-style-dependencies/dependency-1.0.0/src/lib.rs'

        def fail_after_installing_context(tree, path, *args, **kwargs):
            source = tree / context_source
            source.parent.mkdir(parents=True)
            source.write_text('pub struct DependencyType;\n')
            raise OSError('simulated review failure')

        with patch.object(pipeline, 'review_one', side_effect=fail_after_installing_context):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')

        self.assertEqual(worker['pending'], ['src/lib.rs'])
        self.assertEqual(worker['approved'], [])
        self.assertIn('src/lib.rs', worker['errors'])

    def test_resume_drops_findings_for_approved_deleted_paths(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker['approved'] = ['src/removed.rs']
        worker['findings'] = {
            'src/removed.rs': [{'id': 'DOC-001', 'evidence': '旧路径待处理'}],
            'src/lib.rs': [{'id': 'DOC-002', 'evidence': '当前文件待处理'}],
        }
        pipeline.save_session(self.run, session)

        with patch.object(pipeline, 'install_dependency_context'):
            loaded = pipeline.load_session(self.run)

        worker = loaded['workers'][0]
        self.assertNotIn('src/removed.rs', worker['findings'])
        self.assertIn('src/lib.rs', worker['findings'])
        self.assertIn('src/lib.rs', worker['pending'])

    def test_fresh_scan_recovers_clean_report_with_resolved_machine_findings(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['legacy'] = False
        worker = session['workers'][0]
        path = 'src/lib.rs'
        worker.update(done=[], pending=[path], inputs={},
                      findings={path: [{'id': 'DOC-003', 'path': path,
                                        'evidence': '[required-documentation-sections] old error'}]},
                      errors={path: f'风格修复无进展：{path}；仍有未解决项'})
        session['task_attempts'] = {path: 4}
        logs = self.run / 'logs/worker-1/v3'
        logs.mkdir(exist_ok=True)
        report = {'main_file': path, 'inputs': pipeline.fingerprint(self.worker, [path]),
                  'read_paths': [path], 'rules': [{'id': 'DOC-003', 'status': 'N/A'}],
                  'findings': [], 'unresolved': [], 'review_protocol': 4}
        (logs / 'task-0001.accepted.json').write_text(json.dumps(report))
        self.machine.return_value = {'diagnostics': [], 'blocked': [], 'coverage': [
            {'path': path, 'rule_id': 'DOC-003', 'check_id': 'required-documentation-sections',
             'status': 'not_applicable'}]}
        with patch.object(pipeline, 'review_one', side_effect=AssertionError('already reviewed')):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(worker['done'], [path])
        self.assertEqual(worker['pending'], [])
        self.assertEqual(worker['errors'], {})
        self.assertEqual(session['task_attempts'][path], 4)

    def test_resolved_machine_check_allows_only_one_interrupted_report_validation(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['legacy'] = False
        worker = session['workers'][0]
        path = 'src/lib.rs'
        worker.update(done=[], pending=[path], inputs={}, errors={},
                      findings={path: [{'id': 'DOC-003', 'path': path,
                                        'evidence': '[required-documentation-sections] obsolete'}]})
        logs = self.run / 'logs/worker-1/v3'
        logs.mkdir(exist_ok=True)
        report = {'main_file': path, 'inputs': pipeline.fingerprint(self.worker, [path]),
                  'read_paths': [path], 'rules': [{'id': 'DOC-003', 'status': 'N/A'}],
                  'findings': [], 'unresolved': [], 'review_protocol': 4}
        (logs / 'task-0001.accepted.json').write_text(json.dumps(report))
        (logs / 'task-0002.json').write_text(json.dumps(report))
        session['task_attempts'] = {path: 4}
        self.machine.return_value = {'diagnostics': [], 'blocked': [], 'coverage': [
            {'path': path, 'rule_id': 'DOC-003', 'check_id': 'required-documentation-sections',
             'status': 'not_applicable'}]}
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': report['inputs'], 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
            self.assertEqual(session['task_attempts'][path], 5)
            self.assertEqual(worker['done'], [path])
            # Even if the same stale state is encountered again, no sixth call.
            worker['done'] = []
            worker['pending'] = [path]
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 1)
            self.assertEqual(session['task_refresh_allowance'][path], 1)

    def test_refresh_keeps_new_machine_failure_when_old_check_is_resolved(self):
        path = 'src/lib.rs'
        worker = {'findings': {path: [
            {'id': 'DOC-003', 'path': path,
             'evidence': '[required-documentation-sections] obsolete'}]}}
        report = {'coverage': [{'path': path, 'rule_id': 'DOC-003',
                                'check_id': 'required-documentation-sections', 'status': 'pass'}],
                  'diagnostics': [{'path': path, 'rule_id': 'IMPORT-001',
                                   'check_id': 'rustfmt-import-order', 'severity': 'error',
                                   'line': 1, 'column': 1, 'message': 'new error',
                                   'evidence': 'new order', 'help': 'fix imports'}]}
        self.assertEqual(pipeline._refresh_resolved_machine_findings(worker, report), 1)
        self.assertEqual(worker['findings'][path],
                         pipeline.mechanical.repair_findings(report, path))

    def test_refresh_preserves_semantic_unknown_and_still_failing_findings(self):
        findings = [
            {'id': 'DOC-003', 'path': 'src/lib.rs', 'evidence': 'semantic finding'},
            {'id': 'DOC-003', 'path': 'src/lib.rs', 'evidence': '[unknown-check] unresolved'},
            {'id': 'DOC-003', 'path': 'src/lib.rs', 'evidence': '[required-documentation-sections] error'}]
        worker = {'findings': {'src/lib.rs': findings.copy()}}
        report = {'diagnostics': [], 'coverage': [
            {'path': 'src/lib.rs', 'rule_id': 'DOC-003',
             'check_id': 'required-documentation-sections', 'status': 'fail'}]}
        self.assertEqual(pipeline._refresh_resolved_machine_findings(worker, report), 0)
        self.assertEqual(worker['findings']['src/lib.rs'], findings)

    def test_mechanical_error_survives_agent_false_clean_result(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        diagnostic = {'rule_id': 'DOC-001', 'check_id': 'header', 'severity': 'error',
                      'path': 'src/lib.rs', 'line': 1, 'column': 1,
                      'message': 'Missing header', 'evidence': 'no header', 'help': 'Add header'}
        self.machine.return_value = {'diagnostics': [diagnostic], 'coverage': [], 'blocked': []}
        with patch.dict(os.environ, {'RUST_STYLE_REVIEW_MAX_RETRIES': '0'}), \
             patch.object(pipeline, 'review_one', return_value={
                 'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(worker['pending'], ['src/lib.rs'])
        self.assertTrue(worker['errors'])
        self.assertEqual(worker['findings']['src/lib.rs'][0]['id'], 'DOC-001')

    def test_clean_mechanical_scan_still_calls_semantic_reviewer(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'review')
        review.assert_called_once()
        self.assertIn('mechanical_report', review.call_args.kwargs)
        self.assertEqual(worker['done'], ['src/lib.rs'])

    def test_completed_worker_does_not_admit_fresh_mechanical_tasks(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        with patch.object(pipeline, 'review_one') as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        review.assert_not_called()
        self.machine.assert_not_called()
        self.assertEqual(worker['done'], ['src/lib.rs'])
        self.assertEqual(worker['pending'], [])

    def test_blocked_analysis_stops_before_agent(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        self.machine.return_value = {'diagnostics': [], 'coverage': [],
                                    'blocked': [{'path': 'src/lib.rs', 'reason': 'parse error'}]}
        with patch.object(pipeline, 'review_one') as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        review.assert_not_called()
        self.assertIn('<mechanical-analysis>', worker['errors'])

    def test_clean_alignment_changes_are_scanned_without_semantic_recheck(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        def alignment(tree, *args, **kwargs):
            (tree / 'src/lib.rs').write_text('/// Aligned.\npub fn example() {}\n')
            return {'ok': True}
        with patch.object(pipeline, 'finalize_style', side_effect=alignment), \
             patch.object(pipeline, 'review_one', return_value={
                 'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review, \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
        review.assert_not_called()
        self.assertIn('integration_analysis', session)

    def test_actual_run_prepares_original_launcher_before_seed(self):
        seen = []
        def prepare(repo, runtime, *, env):
            seen.append(('prepare', repo))
            (repo / 'managed-update.txt').write_text('updated before seed')
            return dict(env, RUST_STYLE_ANALYZE_SCRIPT=str(repo / '.infra/bin/style-analyze.sh'))
        real_new_session = pipeline.new_session
        def seed(repo, paths, runtime, parallel):
            seen.append(('seed', repo))
            session = real_new_session(repo, paths, runtime, parallel)
            for worker in session['workers']:
                self.assertEqual((Path(worker['tree']) / 'managed-update.txt').read_text(),
                                 'updated before seed')
            return session
        with patch.object(pipeline.mechanical, 'prepare_project', side_effect=prepare), \
             patch.object(pipeline, 'new_session', side_effect=seed), \
             patch.object(pipeline, 'execute_session', return_value=0) as execute:
            self.assertEqual(pipeline.main([str(self.repo)]), 0)
        self.assertEqual([kind for kind, _ in seen], ['prepare', 'seed'])
        self.assertEqual(execute.call_args.kwargs['env']['RUST_STYLE_ANALYZE_SCRIPT'],
                         str(self.repo / '.infra/bin/style-analyze.sh'))

    def test_dry_run_does_not_prepare_or_update_infrastructure(self):
        with patch.object(pipeline.mechanical, 'prepare_project', side_effect=AssertionError('dry-run update')):
            self.assertEqual(pipeline.main(['--dry-run', str(self.repo)]), 0)

    def test_resume_prepares_original_project_not_worker(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        with patch.object(pipeline, '_execute_session', return_value=0) as execute:
            self.assertEqual(pipeline.execute_session(session, self.run, env={}), 0)
        self.prepare.assert_called_once()
        self.assertEqual(self.prepare.call_args.args[0], self.repo)
        self.assertEqual(execute.call_args.kwargs['env']['RUST_STYLE_ANALYZE_SCRIPT'],
                         str(self.repo / '.infra/bin/style-analyze.sh'))

    def test_resume_pruning_preserves_approved_source_deletions(self):
        worker = {'done': ['src/old.rs'], 'pending': [],
                  'approved': ['src/old.rs', '.codex/input.rs']}
        with patch.object(pipeline, 'rust_files', return_value=[]), \
             patch.object(pipeline, 'git', return_value=b'src/old.rs\0'):
            pipeline._prune_out_of_scope_paths(worker, Path('/unused'))
        self.assertEqual(worker['approved'], ['src/old.rs'])
        self.assertEqual(worker['done'], ['src/old.rs'])

    def test_review_context_requires_rust_src_before_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            index = tree / pipeline.INDEX
            index.parent.mkdir(parents=True)
            standard = {'compiler': '/toolchains/1.94.0/bin/rustc', 'missing': 'rust-src missing'}
            index.write_text(json.dumps({'standard_library': standard}))
            with patch.object(pipeline, 'install_dependency_context'):
                with self.assertRaisesRegex(RuntimeError, 'rustup component add rust-src --toolchain 1.94.0'):
                    pipeline._check_review_context(tree)
                standard['root'] = '.codex/rust-style-dependencies/rust-library/current'
                index.write_text(json.dumps({'standard_library': standard}))
                pipeline._check_review_context(tree)

    def test_stalled_review_uses_same_global_retry_configuration(self):
        import threading
        self.legacy(self.result())
        for limit in (0, 1, 3):
            with self.subTest(limit=limit):
                session = pipeline.read_legacy_session(self.run)
                worker = session['workers'][0]
                worker.update(pending=['src/lib.rs'], done=[], inputs={})
                calls = []
                def review(tree, path, *args, **kwargs):
                    calls.append(path)
                    findings = [{'id': 'DOC-002', 'path': path, 'evidence': '未修正'}]
                    return {'inputs': pipeline.fingerprint(tree, [path]), 'changes': {},
                            'unresolved': findings, 'findings': findings}
                with patch.dict(os.environ, {'RUST_STYLE_REVIEW_MAX_RETRIES': str(limit)}), \
                     patch.object(pipeline, 'review_one', side_effect=review):
                    pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
                self.assertEqual(len(calls), min(limit + 1, 2))
                self.assertEqual(worker['pending'], ['src/lib.rs'])

    def test_resume_keeps_completed_review_when_only_standard_library_was_added(self):
        self.assert_index_addition_preserves_review(requeued=False)

    def test_resume_recovers_review_already_requeued_by_standard_library_addition(self):
        self.assert_index_addition_preserves_review(requeued=True)

    def test_resume_recovers_historical_review_despite_changed_source(self):
        self.assert_index_addition_preserves_review(requeued=True, changed_source=True)

    def test_resume_does_not_recover_requeued_review_with_unresolved_findings(self):
        self.assert_index_addition_preserves_review(requeued=True, findings=True)

    def test_resume_keeps_review_when_only_an_unread_dependency_changed(self):
        from rust_style_review_context import CONTEXT
        import hashlib
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        relative = (CONTEXT / 'index.json').as_posix()
        old = {'dependencies': [
            {'package': name, 'version': '1.0.0', 'root': str(CONTEXT / name / 'old'), 'digest': 'old'}
            for name in ('read', 'unread')]}
        data = (json.dumps(old, indent=2) + '\n').encode()
        index = self.worker / relative
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_bytes(data)
        source = self.worker / old['dependencies'][0]['root'] / 'src/lib.rs'
        source.parent.mkdir(parents=True)
        source.write_text('pub struct Value;\n')
        worker['inputs']['src/lib.rs'] = pipeline.fingerprint(
            self.worker, ['src/lib.rs', relative, source.relative_to(self.worker).as_posix()])
        archive = index.parent / 'indexes' / (hashlib.sha256(data).hexdigest() + '.json')
        archive.parent.mkdir()
        archive.write_bytes(data)
        old['dependencies'][1].update(root=str(CONTEXT / 'unread/new'), digest='new')
        index.write_text(json.dumps(old))
        pipeline.save_session(self.run, session)
        with patch.object(pipeline, 'install_dependency_context'):
            loaded = pipeline.load_session(self.run)
        self.assertEqual(loaded['workers'][0]['done'], ['src/lib.rs'])
        self.assertEqual(loaded['workers'][0]['pending'], [])

    def assert_index_addition_preserves_review(self, *, requeued, changed_source=False, findings=False):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        relative = '.codex/rust-style-dependencies/index.json'
        index = self.worker / relative
        index.parent.mkdir(parents=True, exist_ok=True)
        old = {'dependencies': [], 'missing': [], 'locks': [], 'usage': 'read only'}
        index.write_text(json.dumps(old, ensure_ascii=False, indent=2) + '\n')
        worker['inputs']['src/lib.rs'] = pipeline.fingerprint(self.worker, ['src/lib.rs', relative])
        if requeued:
            worker.update(done=[], pending=['src/lib.rs'])
        if findings:
            worker['findings']['src/lib.rs'] = [{'id': 'ATTR-001', 'evidence': 'unresolved'}]
        if changed_source:
            (self.worker / 'src/lib.rs').write_text('pub fn changed() {}\n')
        historical_inputs = dict(worker['inputs']['src/lib.rs'])
        index.write_text(json.dumps({**old, 'standard_library': {'root': 'std-copy'}},
                                   ensure_ascii=False, indent=2) + '\n')
        pipeline.save_session(self.run, session)
        with patch.object(pipeline, 'install_dependency_context'):
            loaded = pipeline.load_session(self.run)
        should_keep = not findings
        self.assertEqual(loaded['workers'][0]['done'], ['src/lib.rs'] if should_keep else [])
        self.assertEqual(loaded['workers'][0]['pending'], [] if should_keep else ['src/lib.rs'])
        if should_keep:
            self.assertEqual(loaded['workers'][0]['inputs']['src/lib.rs'],
                             historical_inputs)

    def test_resume_third_worker_conflict_preserves_first_two_worker_checkpoints(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        old_path = 'tests/store/sqlite_tests.rs'
        workers = [session['workers'][0]]
        for number in (2, 3):
            tree = self.run / f'worker-{number}'
            git(self.repo, 'worktree', 'add', '--detach', str(tree), self.head)
            logs = self.run / 'logs' / tree.name
            logs.mkdir(parents=True)
            (logs / 'session-0001.validated.json').write_text(json.dumps(self.result()))
            workers.append({'tree': str(tree), 'pending': [], 'done': ['src/lib.rs'],
                'approved': [], 'inputs': {'src/lib.rs': pipeline.fingerprint(tree, ['src/lib.rs'])},
                'findings': {}, 'errors': {}})
        for number, worker in enumerate(workers, 1):
            path = f'src/worker{number}.rs'
            (Path(worker['tree']) / path).write_text('pub fn styled() {}\n')
            worker['approved'] = [path]
        workers[2]['approved'].append(old_path)
        session['workers'] = workers
        calls = []
        def merge(destination, source, head, runtime, paths, **kwargs):
            self.assertEqual(kwargs['related_paths'], set().union(*(set(w['approved']) for w in workers)))
            calls.append((str(destination), Path(source).name, set(paths)))
            return {'conflict_paths': [old_path] if len(calls) == 3 else [],
                    'applied_paths': [], 'artifacts': str(runtime)}
        with patch.object(pipeline, 'merge_into_tree', side_effect=merge), \
             patch.object(pipeline, 'review_one', side_effect=AssertionError('不应重新审查已完成文件')), \
             patch.object(pipeline, 'finalize_style', return_value={'ok': True}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.execute_session(session, self.run), 1)
            session = pipeline.load_session(self.run)
            self.assertEqual(session['integration_progress']['next_worker'], 2)
            self.assertEqual(session['integration_progress']['remaining_paths'], [old_path])
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
        self.assertEqual([item[1] for item in calls], ['worker-1', 'worker-2', 'worker-3', 'worker-3'])
        self.assertEqual(calls[-1][2], {old_path})
        self.assertEqual(len({item[0] for item in calls}), 1)

    def test_resume_refreshes_dependency_sources_without_reviving_completed_reviews(self):
        from rust_style_review_context import install_dependency_context
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        dependency = self.root / 'dependency'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="dep"\nversion="1.0.0"\n')
        source = dependency / 'src/lib.rs'
        source.write_text('pub struct Value;\n')
        manifest = self.worker / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\ndep={path="../dependency"}\n')
        install_dependency_context(self.worker)
        index_path = '.codex/rust-style-dependencies/index.json'
        index = json.loads((self.worker / index_path).read_text())
        copied_source = index['dependencies'][0]['root'] + '/src/lib.rs'
        session['workers'][0]['inputs']['src/lib.rs'] = pipeline.fingerprint(
            self.worker, ['src/lib.rs', copied_source, index_path])
        session['phase'] = 'completed'
        pipeline.save_session(self.run, session)
        source.write_text('#[must_use]\npub struct Value;\n')
        loaded = pipeline.load_session(self.run)
        self.assertEqual(loaded['phase'], 'completed')
        self.assertEqual(loaded['workers'][0]['pending'], [])
        self.assertEqual(loaded['workers'][0]['done'], ['src/lib.rs'])

    def test_later_context_task_does_not_replenish_no_progress_repair(self):
        import threading
        self.legacy(self.result(unresolved=[{'id': 'DOC-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        (self.worker / 'src/other.rs').write_text('pub fn other() {}\n')
        (self.worker / 'src/context.rs').write_text('// initial context\n')
        worker['pending'].append('src/other.rs')
        calls = []
        def review(tree, path, *args, **kwargs):
            findings, changes = [], {}
            if path == 'src/lib.rs':
                calls.append(path)
                if len(calls) < 3:
                    findings = [{'id': 'DOC-001', 'path': path, 'evidence': '需要相关上下文修正'}]
                else:
                    (tree / path).write_text('/// Fixed with late context.\npub fn example() {}\n')
                    changes[path] = {'change': 'MODIFIED'}
            elif path == 'src/other.rs':
                (tree / 'src/late.rs').write_text('pub fn late() {}\n')
                changes['src/late.rs'] = {'change': 'ADDED'}
            else:
                (tree / 'src/context.rs').write_text('// context now available\n')
                changes['src/context.rs'] = {'change': 'MODIFIED'}
            inputs = [path, 'src/context.rs'] if path == 'src/lib.rs' else [path]
            return {'inputs': pipeline.fingerprint(tree, inputs), 'changes': changes,
                    'unresolved': findings, 'findings': findings}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(len(calls), 2)
        self.assertEqual(worker['pending'], ['src/lib.rs'])
        self.assertIn('无进展', worker['errors']['src/lib.rs'])
        self.assertIn('src/other.rs', worker['done'])
        self.assertNotIn('src/late.rs', worker['done'])

    def test_org_split_respects_finite_budget_despite_progress(self):
        self.assert_org_split_progress([f'pub struct Type{n};\n' for n in range(5)])

    def test_org_alias_split_respects_finite_budget_despite_progress(self):
        self.assert_org_split_progress([
            f'type Api{n} = unsafe extern "system" fn(u32) -> bool;\n' for n in range(5)])

    def test_resolving_findings_does_not_renew_persisted_repair_budget(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        rounds = [ ['ORG-003', 'DOC-002'], ['ORG-003', 'DOC-002', 'COMP-001'],
                   ['ORG-003', 'DOC-002'], ['DOC-002'], [] ]
        calls = []
        def review(tree, path, *args, **kwargs):
            rules = rounds[len(calls)]
            calls.append(path)
            (tree / path).write_text(f'// repair {len(calls)}\npub fn example() {{}}\n')
            findings = [{'id': rule, 'path': path, 'evidence': '仍待修正'} for rule in rules]
            return {'inputs': pipeline.fingerprint(tree, [path]),
                    'changes': {path: {'change': 'MODIFIED'}},
                    'unresolved': findings, 'findings': findings}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(len(calls), 4)
        self.assertEqual(worker['pending'], ['src/lib.rs'])
        self.assertIn('src/lib.rs', worker['errors'])
        self.assertEqual(session['task_attempts']['src/lib.rs'], 4)

    def test_reappearing_finding_cannot_renew_repair_budget_forever(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        calls = []
        def review(tree, path, *args, **kwargs):
            calls.append(path)
            self.assertLessEqual(len(calls), 6, '反复出现同一规则不得无限重置额度')
            (tree / path).write_text(f'// repair {len(calls)}\npub fn example() {{}}\n')
            rules = ['ORG-003', 'DOC-002'] if len(calls) % 2 else ['ORG-003']
            findings = [{'id': rule, 'path': path, 'evidence': '重复发现'} for rule in rules]
            return {'inputs': pipeline.fingerprint(tree, [path]),
                    'changes': {path: {'change': 'MODIFIED'}},
                    'unresolved': findings, 'findings': findings}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertTrue(worker['errors'])
        self.assertEqual(worker['pending'], ['src/lib.rs'])

    def assert_org_split_progress(self, declarations):
        import threading
        self.legacy(self.result(unresolved=[{'id': 'ORG-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        main = self.worker / 'src/lib.rs'
        main.write_text(''.join(declarations))
        steps = []
        def review(tree, path, *args, **kwargs):
            steps.append(path)
            main.write_text(main.read_text().replace(declarations[len(steps) - 1], ''))
            findings = ([{'id': 'ORG-001', 'path': path, 'evidence': '继续拆分剩余类型'}]
                        if len(steps) < 5 else [])
            result = {'inputs': pipeline.fingerprint(tree, [path]),
                      'changes': {path: {'change': 'MODIFIED'}},
                      'unresolved': findings, 'findings': findings}
            if kwargs.get('org_repair'):
                moved = {'symbol': f'Type{len(steps) - 1}', 'source': path, 'owner': 'src/moved.rs',
                         'module_entry': path, 'status': 'MOVED'}
                pending = {**moved, 'symbol': f'Type{len(steps)}', 'status': 'PENDING'}
                result.update(org_targets=[moved, pending], org_moves=[moved])
            return result
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(len(steps), 4)
        self.assertEqual(worker['pending'], ['src/lib.rs'])
        self.assertIn('src/lib.rs', worker['errors'])
        self.assertEqual(session['task_attempts']['src/lib.rs'], 4)

    def test_known_semantic_finding_survives_interrupted_repair(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[])
        finding = {'id': 'TEST-001', 'path': 'src/lib.rs', 'evidence': '需要核对真实访问边界'}
        worker['findings']['src/lib.rs'] = [finding]
        def review(tree, path, *args, mode, **kwargs):
            if mode == 'fix':
                raise RuntimeError('interrupted')
            return {'inputs': pipeline.fingerprint(tree, [path]), 'changes': {},
                    'findings': [finding], 'unresolved': [finding]}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        saved = json.loads((self.run / pipeline.SESSION).read_text())
        self.assertEqual(saved['workers'][0]['findings']['src/lib.rs'], [finding])
        session = pipeline.load_session(self.run)
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'findings': [], 'unresolved': []}) as resumed:
            pipeline._worker(session, session['workers'][0], self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(resumed.call_args.kwargs['repair_findings'], [finding])

    def test_context_changes_do_not_create_new_semantic_findings_or_budgets(self):
        import threading
        self.legacy(self.result(unresolved=[{'id': 'DOC-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        helper = self.worker / 'src/context.rs'
        helper.write_text('// initial\n')
        for n in range(1, 21):
            (self.worker / f'src/change{n}.rs').write_text('pub fn update() {}\n')
        worker['pending'].append('src/change1.rs')
        repairs = []
        def review(tree, path, *args, mode, **kwargs):
            findings = []
            changes = {}
            if path == 'src/lib.rs':
                if mode == 'review':
                    findings = [{'id': 'DOC-001', 'path': path, 'evidence': 'new context needs comment'}]
                else:
                    repairs.append(path)
                    (tree / path).write_text(f'// revision {len(repairs)}\npub fn example() {{}}\n')
                    changes[path] = {'change': 'MODIFIED'}
                    if 1 < len(repairs) < 21:
                        worker['pending'].append(f'src/change{len(repairs)}.rs')
            elif mode == 'fix':
                helper.write_text(f'// updated by {path}\n')
                changes['src/context.rs'] = {'change': 'MODIFIED'}
            inputs = [path, 'src/context.rs'] if path == 'src/lib.rs' else [path]
            return {'inputs': pipeline.fingerprint(tree, inputs),
                    'changes': changes, 'unresolved': findings, 'findings': findings}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(len(repairs), 1, worker['errors'])
        self.assertEqual(worker['errors'], {})
        self.assertEqual(worker['pending'], [])

    def test_paired_ui_snapshot_reaches_original_repo_and_is_not_a_rust_task(self):
        self.legacy(self.result(unresolved=[{'id': 'DOC-001'}]))
        session = pipeline.read_legacy_session(self.run)
        seen = []
        def review(tree, path, *args, **kwargs):
            seen.append((tree == self.worker, path))
            (tree / path).write_text('/// Header.\npub fn example() {}\n')
            (tree / 'src/lib.stderr').write_text('error: expected fixture diagnostic\n')
            return {'inputs': pipeline.fingerprint(tree, [path, 'src/lib.stderr']),
                    'changes': {path: {'change': 'MODIFIED'}, 'src/lib.stderr': {'change': 'ADDED'}},
                    'unresolved': [], 'findings': []}
        with patch.object(pipeline, 'review_one', side_effect=review), \
             patch.object(pipeline, 'finalize_style', return_value={'ok': True}):
            code = pipeline.execute_session(session, self.run)
        self.assertEqual(code, 0)
        # The integration copy has identical reviewed source/snapshot inputs.
        self.assertEqual(seen, [(True, 'src/lib.rs')])
        self.assertEqual((self.repo / 'src/lib.stderr').read_text(), 'error: expected fixture diagnostic\n')

    def test_unknown_original_standard_stops_without_erasing_progress(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['rules_digest'] = 'old-single-document-digest'
        pipeline.save_session(self.run, session)
        before = (self.run / pipeline.SESSION).read_bytes()
        with self.assertRaisesRegex(ValueError, '原进度保留'):
            pipeline.load_session(self.run)
        self.assertEqual((self.run / pipeline.SESSION).read_bytes(), before)
        self.assertEqual(session['workers'][0]['done'], ['src/lib.rs'])

    def test_fix_no_errors_does_not_allocate_or_execute(self):
        for severity in (None, 'info'):
            self.machine.return_value = {'diagnostics': ([] if severity is None else [
                {'path': 'src/lib.rs', 'severity': severity}]), 'coverage': [], 'blocked': []}
            with patch.object(pipeline, 'new_session') as allocate, \
                 patch.object(pipeline, 'execute_session') as execute:
                self.assertEqual(pipeline.main(['--fix', str(self.repo)]), 0)
            allocate.assert_not_called()
            execute.assert_not_called()

    def test_fix_filters_errors_before_parallel_allocation(self):
        (self.repo / 'src/clean.rs').write_text('pub fn clean() {}\n')
        self.machine.return_value = {'diagnostics': [
            {'path': 'src/lib.rs', 'severity': 'error'}], 'coverage': [], 'blocked': []}
        with patch.object(pipeline, 'new_session', return_value={'workers': [],
                'integration': str(self.integration)}) as allocate, \
             patch.object(pipeline, 'execute_session', return_value=0) as execute:
            self.assertEqual(pipeline.main(['--fix', str(self.repo)]), 0)
        self.assertEqual(allocate.call_args.args[1], ['src/lib.rs'])
        self.assertEqual(allocate.call_args.args[3], 5)
        self.assertEqual(execute.call_args.args[0]['selection_mode'], 'analyzer_errors')
        self.assertEqual(set(execute.call_args.args[0]['initial_scan_paths']),
                         {'src/lib.rs', 'src/clean.rs'})

    def test_fix_dry_run_scans_without_prepare_or_worktrees(self):
        with patch.object(pipeline, 'new_session') as allocate:
            self.assertEqual(pipeline.main(['--fix', '--dry-run', str(self.repo)]), 0)
        self.machine.assert_called_once()
        self.prepare.assert_not_called()
        allocate.assert_not_called()

    def test_fix_blocked_scan_stops_before_worktrees(self):
        self.machine.return_value = {'diagnostics': [], 'coverage': [
            {'status': 'blocked'}], 'blocked': []}
        with patch.object(pipeline, 'new_session') as allocate:
            with self.assertRaisesRegex(RuntimeError, '确定性分析未完成'):
                pipeline.main(['--fix', str(self.repo)])
        allocate.assert_not_called()

    def test_fix_rejects_review_mode(self):
        with self.assertRaises(SystemExit):
            pipeline.main(['--fix', '--mode', 'review', str(self.repo)])

    def test_fix_worker_leaves_new_error_file_assignment_to_coordinator(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session.update(selection_mode='analyzer_errors', initial_scan_paths=['src/lib.rs'],
                       requested_scopes=['src'])
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        calls = []
        def review(tree, path, *args, **kwargs):
            calls.append(path)
            self.assertTrue(kwargs['repository_scope'])
            if path == 'src/lib.rs':
                (tree / 'src/clean.rs').write_text('pub fn clean() {}\n')
                (tree / 'src/error.rs').write_text('pub fn error() {}\n')
                (tree / 'Cargo.toml').write_text('changed config\n')
            changes = {name: {'change': 'ADDED'} for name in (
                'src/clean.rs', 'src/error.rs', 'Cargo.toml')} if len(calls) == 1 else {}
            return {'inputs': pipeline.fingerprint(tree, [path]), 'changes': changes,
                    'unresolved': [], 'findings': []}
        def analyze(tree, paths, *args, **kwargs):
            hits = [{'path': 'src/error.rs', 'severity': 'error', 'rule_id': 'DOC-001',
                     'check_id': 'test', 'line': 1, 'column': 1, 'message': 'bad',
                     'evidence': 'bad', 'help': 'fix'}] if len(calls) == 1 else []
            return {'diagnostics': hits, 'coverage': [], 'blocked': []}
        with patch.object(pipeline, 'review_one', side_effect=review), \
             patch.object(pipeline.mechanical, 'analyze', side_effect=analyze):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(calls, ['src/lib.rs'])
        self.assertEqual(worker['pending'], [])
        self.assertIn('Cargo.toml', worker['approved'])
        self.assertIn('src/clean.rs', worker['approved'])

    def test_fix_resume_rejects_mode_switch_before_completed_fastpath(self):
        for saved in ({'phase': 'completed', 'mode': 'fix'},
                      {'phase': 'completed', 'mode': 'review'}):
            with patch.object(pipeline, 'load_session', return_value=saved), \
                 self.assertRaises(SystemExit):
                pipeline.main(['--resume', str(self.run), '--fix'])

    def test_fix_resume_inherits_selection_without_flag(self):
        session = {'phase': 'incomplete', 'mode': 'fix', 'repo': str(self.repo),
                   'workers': [], 'integration': str(self.integration),
                   'selection_mode': 'analyzer_errors'}
        with patch.object(pipeline, 'load_session', return_value=session), \
             patch.object(pipeline, 'execute_session', return_value=0) as execute:
            self.assertEqual(pipeline.main(['--resume', str(self.run)]), 0)
        self.assertEqual(execute.call_args.args[0]['selection_mode'], 'analyzer_errors')

    def test_fix_integration_compares_changes_against_dirty_seed(self):
        unchanged = 'outside.rs'
        restored = 'src/lib.rs'
        generated = 'related.rs'
        for tree in (self.integration, self.worker):
            (tree / unchanged).write_text('pub fn previous_edit() {}\n')
        (self.integration / restored).write_text('pub fn previous_version() {}\n')
        (self.worker / generated).write_text('pub fn new_style_module() {}\n')
        session = {'selection_mode': 'analyzer_errors',
                   'seed_integration': str(self.integration),
                   'initial_scan_paths': [restored]}

        self.assertEqual(pipeline._changes(session, self.worker), {restored, generated})
        self.assertEqual(pipeline._selection_sources(session, self.worker), {restored, generated})

    def test_fix_writeback_uses_dirty_seed_for_changes_to_same_line(self):
        path = 'src/lib.rs'
        for tree in (self.repo, self.integration):
            (tree / path).write_text('pub fn previous_edit() {}\n')
        refined = 'pub fn previous_edit() { /* documented intent */ }\n'
        (self.worker / path).write_text(refined)
        session = {'selection_mode': 'analyzer_errors',
                   'seed_integration': str(self.integration)}

        def unexpected_agent(*args, **kwargs):
            self.fail('The caller baseline should make a conflict-free merge possible')

        result = pipeline.write_back(self.repo, self.worker, self.head,
                                     self.run / 'dirty-scope-writeback', {path},
                                     run_codex=unexpected_agent,
                                     base_tree=pipeline._dirty_seed(session, self.worker))
        self.assertEqual(result['applied_paths'], [path])
        self.assertEqual((self.repo / path).read_text(), refined)

    def test_fix_integration_fresh_clean_changes_do_not_get_semantic_review(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session.update(selection_mode='analyzer_errors', initial_scan_paths=['src/lib.rs'],
                       requested_scopes=['src'], hit_history=['src/lib.rs'])
        for path in ('src/new.rs', 'src/bad.rs'):
            (self.integration / path).write_text('pub fn created() {}\n')
        # Accepted semantic history survives Cargo.toml drift; only the current error is assigned.
        session['workers'][0]['inputs']['src/lib.rs'] = pipeline.fingerprint(
            self.integration, ['src/lib.rs', 'Cargo.toml'])
        (self.integration / 'Cargo.toml').write_text(
            (self.integration / 'Cargo.toml').read_text() + '\n# changed config\n')
        self.machine.side_effect = [
            {'diagnostics': [{'path': 'src/bad.rs', 'severity': 'error'}], 'coverage': [], 'blocked': []},
            {'diagnostics': [], 'coverage': [], 'blocked': []}]
        def worker_run(session, worker, *args):
            worker['done'] = list(worker['pending'])
            worker['pending'] = []
        with patch.object(pipeline, '_worker', side_effect=worker_run) as review:
            pipeline._integration_review(session, self.run, self.integration,
                                         changed={'src/new.rs', 'src/bad.rs'})
        self.assertEqual(set(review.call_args.args[1]['done']), {'src/bad.rs'})
        self.assertIn('src/new.rs', self.machine.call_args.args[1])

    def test_fix_load_preserves_broad_approved_sources(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['selection_mode'] = 'analyzer_errors'
        (self.worker / 'outside.rs').write_text('pub fn extra() {}\n')
        session['workers'][0]['approved'] = ['outside.rs', 'Cargo.toml']
        pipeline.save_session(self.run, session)
        loaded = pipeline.load_session(self.run)
        self.assertEqual(loaded['workers'][0]['approved'], ['outside.rs', 'Cargo.toml'])

    def test_fix_non_rust_reviewer_edit_requires_fresh_alignment(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['selection_mode'] = 'analyzer_errors'
        calls = []
        def semantic(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                (self.integration / 'README.md').write_text('reviewer edit\n')
        with patch.object(pipeline, '_integration_review', side_effect=semantic), \
             patch.object(pipeline, 'finalize_style', return_value={'ok': True}) as finalize:
            report = pipeline._settle_integrated_style(session, self.integration, self.run,
                set(), model=None, env=None, skip_alignment=False,
                prepare_environment=None, dependency_repairs=None)
        self.assertTrue(report['ok'])
        self.assertEqual(finalize.call_count, 2)
        self.assertTrue(finalize.call_args.kwargs['repository_scope'])

    def test_fix_worker_does_not_enqueue_another_workers_initial_hit(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session.update(selection_mode='analyzer_errors', initial_scan_paths=['src/lib.rs', 'src/other.rs'],
                       requested_scopes=['src'], hit_history=['src/lib.rs', 'src/other.rs'])
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        session['workers'].append({'tree': str(self.run / 'worker-2'),
                                   'pending': ['src/other.rs'], 'done': [], 'approved': []})
        (self.worker / 'src/other.rs').write_text('pub fn other() {}\n')
        diagnostic = {'path': 'src/other.rs', 'severity': 'error', 'rule_id': 'DOC-001',
                      'check_id': 'test', 'line': 1, 'column': 1, 'message': 'bad',
                      'evidence': 'bad', 'help': 'fix'}
        self.machine.return_value = {'diagnostics': [diagnostic], 'coverage': [], 'blocked': []}
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(review.call_count, 1)
        self.assertEqual(worker['done'], ['src/lib.rs'])

    def test_fix_pristine_unrelated_tracked_symlink_does_not_block_worker(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        docs = self.worker / 'docs'
        docs.mkdir()
        (docs / 'guide.txt').write_text('guide\n')
        (docs / 'guide-link.txt').symlink_to('guide.txt')
        git(self.worker, 'add', 'docs')
        git(self.worker, 'commit', '-qm', 'unrelated documentation link')
        session.update(selection_mode='analyzer_errors', initial_scan_paths=['src/lib.rs'],
                       requested_scopes=['src'], hit_history=['src/lib.rs'])
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[], inputs={})
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        review.assert_called_once()
        self.assertEqual(worker['done'], ['src/lib.rs'])
        self.assertEqual(worker['errors'], {})
        self.assertNotIn('docs/guide-link.txt', pipeline._project_paths(self.worker))
        # A changed link still participates in actual-change safety validation.
        (docs / 'guide-link.txt').unlink()
        (docs / 'guide-link.txt').symlink_to('../src/lib.rs')
        self.assertIn('docs/guide-link.txt', pipeline._changes(session, self.worker))
        with self.assertRaises(ValueError):
            pipeline.fingerprint(self.worker, pipeline._changes(session, self.worker))

    def setUp(self):
        agent = patch.object(pipeline, 'run_codex',
                             side_effect=AssertionError('unmocked agent call in scheduling test'))
        agent.start()
        self.addCleanup(agent.stop)
        prepare = patch.object(pipeline.mechanical, 'prepare_project',
                               side_effect=lambda repo, runtime, env=None: dict(os.environ if env is None else env,
                                   RUST_STYLE_ANALYZE_SCRIPT=str(repo / '.infra/bin/style-analyze.sh')))
        self.prepare = prepare.start()
        self.addCleanup(prepare.stop)
        # This suite isolates scheduling from the analyzer executable and real LLM.
        analysis = patch.object(pipeline.mechanical, 'analyze', return_value={
            'diagnostics': [], 'coverage': [], 'blocked': [], 'report_path': 'test-report.json'})
        self.machine = analysis.start()
        self.addCleanup(analysis.stop)
        real_review = pipeline.review_one
        def semantic(tree, path, *args, **kwargs):
            if not Path(tree).name.startswith('integration'):
                return real_review(tree, path, *args, **kwargs)
            return {'inputs': pipeline.fingerprint(tree, [path]), 'changes': {},
                    'unresolved': [], 'findings': []}
        review = patch.object(pipeline, 'review_one', side_effect=semantic)
        review.start()
        self.addCleanup(review.stop)
        pinned = patch.object(pipeline.standard_source, '_run_snapshot', None, create=True)
        pinned.start()
        self.addCleanup(pinned.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        (self.repo / 'src').mkdir()
        (self.repo / 'src/lib.rs').write_text('pub fn example() {}\n')
        (self.repo / 'Cargo.toml').write_text('[package]\nname="example"\nversion="0.1.0"\nedition="2021"\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'fixture')
        self.head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.run = self.root / 'run'
        self.run.mkdir()
        self.worker = self.run / 'worker-1'
        self.integration = self.run / 'integration'
        for tree in (self.worker, self.integration):
            git(self.repo, 'worktree', 'add', '--detach', str(tree), self.head)

    def legacy(self, result):
        manifest = {'repo': str(self.repo), 'head': self.head,
                    'integration': str(self.integration), 'workers': [str(self.worker)],
                    'groups': [['src/lib.rs']], 'baseline_style_log': '/missing/old.log'}
        (self.run / 'manifest.json').write_text(json.dumps(manifest))
        logs = self.run / 'logs/worker-1'
        logs.mkdir(parents=True)
        (logs / 'session-0001.validated.json').write_text(json.dumps(result))
        return self.run / 'manifest.json'

    def result(self, *, unresolved=None):
        return {'main_file': 'src/lib.rs',
                'rules_digest': pipeline.standard_source.digest(),
                'rules_source': pipeline.standard_source.provenance(),
                'rules': [{'id': rule, 'status': 'PASS', 'evidence': 'checked'}
                          for rule in sorted(pipeline.rule_ids(pipeline.RULES))],
                'inline_tests': [], 'read_paths': ['src/lib.rs'], 'changed_paths': [],
                'unresolved': unresolved or [], 'validations': [{'command': 'cargo check --locked',
                    'exit_code': 101, 'evidence': 'old dependency failure'}]}

    def test_legacy_import_reuses_style_despite_cargo_failure_and_missing_baseline_log(self):
        manifest = self.legacy(self.result())
        before = manifest.read_bytes()
        (self.worker / 'Cargo.lock').write_text('historical generated lock\n')
        session = pipeline.read_legacy_session(self.run)
        self.assertEqual(session['workers'][0]['pending'], [])
        self.assertEqual(session['workers'][0]['done'], ['src/lib.rs'])
        self.assertEqual(manifest.read_bytes(), before)
        self.assertFalse((self.run / 'session-v3.json').exists())
        self.assertEqual((self.worker / 'Cargo.lock').read_text(), 'historical generated lock\n')

    def test_completed_session_keeps_progress_when_upstream_standard_changes(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['phase'] = 'completed'
        pipeline.save_session(self.run, session)
        old_digest = session['rules_digest']
        pipeline.standard_source.save_snapshot(self.run)
        updated = self.root / 'new-authority/style-standard'
        updated.mkdir(parents=True)
        for name, source in pipeline.standard_source.sources().items():
            target = updated / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
        (updated / 'rust-file-header.md').write_text('new authority header')
        with patch.object(pipeline.standard_source.standard, 'current_snapshot', return_value=updated):
            loaded = pipeline.load_session(self.run)
        self.assertEqual(loaded['rules_digest'], old_digest)
        self.assertEqual(loaded['phase'], 'completed')
        self.assertEqual(loaded['workers'][0]['done'], ['src/lib.rs'])
        self.assertEqual(loaded['workers'][0]['pending'], [])
        self.assertTrue(list((self.run / 'resume-checkpoints').glob('session-*.json')))

    def test_legacy_report_without_current_standard_proof_is_requeued(self):
        result = self.result()
        result.pop('rules_digest', None)
        result.pop('rules_source', None)
        self.legacy(result)
        session = pipeline.read_legacy_session(self.run)
        self.assertEqual(session['workers'][0]['done'], [])
        self.assertEqual(session['workers'][0]['pending'], ['src/lib.rs'])

    def test_legacy_pending_style_issue_is_not_mistaken_for_completed(self):
        self.legacy(self.result(unresolved=[{'id': 'DOC-001', 'path': 'src/lib.rs', 'evidence': 'pending'}]))
        session = pipeline.read_legacy_session(self.run)
        self.assertEqual(session['workers'][0]['pending'], ['src/lib.rs'])

    def test_legacy_new_rust_file_is_preserved_and_queued(self):
        self.legacy(self.result())
        (self.worker / 'src/new.rs').write_text('pub fn added() {}\n')
        session = pipeline.read_legacy_session(self.run)
        self.assertIn('src/new.rs', session['workers'][0]['pending'])
        self.assertIn('src/new.rs', session['workers'][0]['approved'])

    def test_legacy_worker_path_escape_is_rejected(self):
        manifest = self.legacy(self.result())
        data = json.loads(manifest.read_text())
        data['workers'] = [str(self.repo)]
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'worker|路径'):
            pipeline.read_legacy_session(self.run)

    def test_completed_task_keeps_historical_review_when_context_changes(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        pipeline.save_session(self.run, session)
        (self.worker / 'src/lib.rs').write_text('pub fn changed() {}\n')
        loaded = pipeline.load_session(self.run)
        self.assertEqual(loaded['workers'][0]['pending'], [])
        self.assertEqual(loaded['workers'][0]['done'], ['src/lib.rs'])

    def test_resume_accepts_owned_relocated_integration_and_recovers_missing_alias(self):
        from rust_style_review_environment import prepare_dependencies
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        dependency = self.repo.parent / 'dependency'
        dependency.mkdir()
        (dependency / 'Cargo.toml').write_text('[package]\nname="dep"\nversion="1.0.0"\n')
        manifest = self.integration / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\ndep={path="../../' + self.repo.parent.name + '/dependency"}\n')
        (self.integration / 'src/untracked.rs').write_text('// preserved\n')
        prepare_dependencies(self.repo, self.integration, self.run)
        pipeline.save_session(self.run, session)
        loaded = pipeline.load_session(self.run)
        self.assertEqual(loaded['workers'][0]['pending'], [])
        self.assertEqual(loaded['integration'], str(self.integration))
        destination = self.integration.resolve()
        self.assertNotEqual(destination, self.integration)
        # Model a crash after Git moved the tree but before its old entry was linked.
        self.integration.unlink()
        pipeline.load_session(self.run)
        self.assertEqual(self.integration.resolve(), destination)
        self.assertEqual((self.integration / 'src/untracked.rs').read_text(), '// preserved\n')

    def _check_relocated_analysis(self, *, resumed):
        from rust_style_review_environment import prepare_dependencies
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        dependency = self.repo.parent / 'dependency'
        dependency.mkdir()
        (dependency / 'Cargo.toml').write_text('[package]\nname="dep"\nversion="1.0.0"\n')
        for tree in (self.integration, self.worker):
            manifest = tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text() + '[dependencies]\ndep={path="../../'
                                + self.repo.parent.name + '/dependency"}\n')
        if resumed:
            prepare_dependencies(self.repo, self.integration, self.run)
            pipeline.save_session(self.run, session)
            session = pipeline.load_session(self.run)
        report = self.machine.return_value
        def analyze(tree, *args, **kwargs):
            # Preserve the real analyzer's root-path contract at this boundary.
            if Path(tree).is_symlink():
                raise pipeline.mechanical.AnalysisError('确定性检查项目不能是符号链接')
            self.assertEqual(Path(tree), Path(tree).resolve())
            self.assertTrue((Path(tree) / 'Cargo.toml').is_file())
            return report
        self.machine.side_effect = analyze
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
        self.assertTrue(any('integration-layout' in str(call.args[0])
                            for call in self.machine.call_args_list))

    def test_analysis_uses_physical_tree_after_dependency_relocation(self):
        self._check_relocated_analysis(resumed=False)

    def test_analysis_uses_physical_tree_on_relocated_resume(self):
        self._check_relocated_analysis(resumed=True)

    def test_resume_rejects_unowned_integration_symlink(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['integration'] = str(self.run / 'unowned-integration')
        Path(session['integration']).symlink_to(self.integration)
        pipeline.save_session(self.run, session)
        with self.assertRaisesRegex(ValueError, '路径不合法|映射'):
            pipeline.load_session(self.run)

    def test_resume_invalidates_previous_clippy_warning_acceptance(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['phase'] = 'completed'
        session['checked_fingerprint'] = {}
        session['integrated_fingerprint'] = 'preserve-integration'
        session['final_style'] = {'ok': True, 'commands': [
            {'name': 'alignment', 'exit_code': 1}, {'name': 'syntax', 'exit_code': 0}],
            'warnings': [{'kind': 'alignment-extra-check', 'phase': 'clippy'}]}
        pipeline.save_session(self.run, session)
        loaded = pipeline.load_session(self.run)
        self.assertEqual(loaded['phase'], 'alignment')
        self.assertNotIn('checked_fingerprint', loaded)
        self.assertEqual(loaded['integrated_fingerprint'], 'preserve-integration')
        self.assertEqual(loaded['workers'][0]['pending'], [])

    def test_legacy_scheduler_inputs_do_not_invalidate_completed_style(self):
        result = self.result()
        result['read_paths'].append('.codex/rust-style-rules/rust-coding-standard.md')
        self.legacy(result)
        session = pipeline.read_legacy_session(self.run)
        self.assertNotIn('.codex/rust-style-rules/rust-coding-standard.md',
                         session['workers'][0]['inputs']['src/lib.rs'])
        self.assertIn('旧协议', session['legacy_provenance'])

    def test_review_findings_never_turn_successful_on_next_resume(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['mode'] = 'review'
        session['workers'][0]['findings'] = {'src/lib.rs': [{'id': 'DOC-001'}]}
        self.assertEqual(pipeline.execute_session(session, self.run, mode='review'), 1)
        self.assertEqual(session['phase'], 'partial')
        with patch.object(pipeline, 'execute_session', return_value=1) as execute:
            self.assertEqual(pipeline.main(['--resume', str(self.run)]), 1)
        self.assertEqual(execute.call_args.kwargs['mode'], 'review')

    def test_resume_skips_review_and_runs_merge_alignment_syntax_writeback_in_order(self):
        self.legacy(self.result())
        events = []
        def finalize(*args, **kwargs):
            events.append('alignment-and-syntax')
            return {'ok': True, 'changed_paths': [], 'unresolved': []}
        def write(*args, **kwargs):
            events.append('writeback')
            return {'applied_paths': [], 'conflict_paths': [], 'artifacts': str(self.run)}
        with patch.object(pipeline, 'review_one', side_effect=AssertionError('completed task rerun')), \
             patch.object(pipeline, 'finalize_style', side_effect=finalize), \
             patch.object(pipeline, 'write_back', side_effect=write):
            self.assertEqual(pipeline.main(['--resume', str(self.run)]), 0)
        self.assertEqual(events, ['alignment-and-syntax', 'writeback'])
        self.assertEqual(json.loads((self.run / 'session-v3.json').read_text())['phase'], 'completed')

    def test_resume_keeps_unresolved_merge_instead_of_claiming_success(self):
        self.legacy(self.result())
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True, 'changed_paths': [], 'unresolved': []}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [],
                 'conflict_paths': ['src/lib.rs'], 'artifacts': str(self.run)}):
            self.assertNotEqual(pipeline.main(['--resume', str(self.run)]), 0)
        self.assertEqual(json.loads((self.run / 'session-v3.json').read_text())['phase'], 'conflicts')

    def test_skip_alignment_resume_parses_and_writes_back_without_changing_index(self):
        self.legacy(self.result())
        (self.worker / 'src/lib.rs').write_text('/// Reviewed example.\npub fn example() {}\n')
        head = git(self.repo, 'rev-parse', 'HEAD')
        index = git(self.repo, 'ls-files', '--stage', '-v', '-z')
        # Identical completed review inputs survive integration without another agent call.
        with patch.object(pipeline, 'review_one', side_effect=AssertionError(
                'valid completed review unexpectedly repeated')) as review, \
             patch.object(pipeline, 'run_codex', side_effect=AssertionError('unexpected agent')):
            self.assertEqual(pipeline.main(['--resume', str(self.run), '--skip-alignment']), 0)
        review.assert_not_called()
        saved = json.loads((self.run / 'session-v3.json').read_text())
        self.assertEqual(saved['phase'], 'completed')
        self.assertTrue(saved['final_style']['alignment_skipped'])
        self.assertTrue(saved['checked_alignment_skipped'])
        commands = saved['final_style']['commands']
        self.assertTrue(any(item['name'] == 'syntax' for item in commands))
        self.assertFalse(any(item['name'] == 'alignment' for item in commands))
        self.assertIn('Reviewed example.', (self.repo / 'src/lib.rs').read_text())
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(self.repo, 'ls-files', '--stage', '-v', '-z'), index)

    def test_normal_resume_after_skipped_completion_requires_full_alignment(self):
        self.legacy(self.result())
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True, 'commands': []}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.main(['--resume', str(self.run), '--skip-alignment']), 0)
        alignments = []
        def check(*args, **kwargs):
            alignments.append(kwargs.get('alignment', True))
            return {'ok': True, 'commands': []}
        with patch.object(pipeline, 'finalize_style', side_effect=check), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.main(['--resume', str(self.run)]), 0)
        self.assertEqual(alignments, [True], '跳过检查的完成记录不能充当完整 alignment 成功')

    def test_skip_alignment_still_blocks_writeback_on_syntax_failure(self):
        self.legacy(self.result())
        with patch.object(pipeline, 'finalize_style', return_value={'ok': False, 'commands': []}) as check, \
             patch.object(pipeline, 'write_back', side_effect=AssertionError('failed syntax written back')):
            self.assertEqual(pipeline.main(['--resume', str(self.run), '--skip-alignment']), 1)
        self.assertFalse(check.call_args.kwargs['alignment'])

    def test_dry_run_does_not_run_cargo_or_create_worktrees(self):
        with patch.object(pipeline, 'run_codex', side_effect=AssertionError('agent invoked')):
            self.assertEqual(pipeline.main(['--dry-run', str(self.repo)]), 0)
        self.assertEqual(len(git(self.repo, 'worktree', 'list', '--porcelain').split(b'worktree ')), 4)

    def test_progress_restores_total_and_worker_details_after_legacy_import(self):
        self.legacy(self.result())
        (self.worker / 'src/lib.rs').write_text('/// Example.\npub fn example() {}\n')
        session = pipeline.read_legacy_session(self.run)
        session['workers'][0]['session_changed_paths'] = ['src/lib.rs']
        output = io.StringIO()
        with redirect_stdout(output):
            pipeline.report_progress(session, self.run, workers=True)
        text = output.getvalue()
        for expected in (f'审查目录：{self.repo}；运行目录：{self.run}',
                         '进度：1/1（100.0%）；当前有效已审查 1；跳过 0；历史累计改动路径 1（含续跑前记录，非当前净差异）',
                         f'worker-1  当前有效已审查 1；跳过 0；待处理 无；工作目录 {self.worker}',
                         '最近会话改动：\n      src/lib.rs'):
            self.assertIn(expected, text)

    def test_resume_reports_context_stages_and_completed_file_counts(self):
        self.legacy(self.result())
        output = io.StringIO()
        with redirect_stdout(output), \
             patch.object(pipeline, 'finalize_style', return_value={'ok': True}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [],
                 'conflict_paths': [], 'artifacts': str(self.run)}):
            self.assertEqual(pipeline.main(['--resume', str(self.run)]), 0)
        text = output.getvalue()
        for expected in ('恢复运行：', '原仓库：', '集成 worktree：', 'worker-1 worktree：',
                         'worker-1 日志目录：', '进度：1/1（100.0%）',
                         '合并 worker-1', '全项目 alignment', '合并到原始工作树'):
            self.assertIn(expected, text)

    def test_worker_reports_skipped_and_modified_paths_without_losing_progress(self):
        import threading
        self.legacy(self.result(unresolved=[{'id': 'DOC-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker['pending'].insert(0, 'src/moved.rs')
        result = {'inputs': {}, 'changes': {'src/lib.rs': {'change': 'MODIFIED'}},
                  'unresolved': [], 'findings': []}
        output = io.StringIO()
        def review(*args, **kwargs):
            (self.worker / 'src/lib.rs').write_text('/// Example.\npub fn example() {}\n')
            return result
        with redirect_stdout(output), patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        text = output.getvalue()
        for expected in ('跳过已删除或移动：src/moved.rs', '已修改：src/lib.rs',
                         '本次改动：src/lib.rs', '进度：2/2（100.0%）；当前有效已审查 1；跳过 1',
                         'worker-1 文件审查完成'):
            self.assertIn(expected, text)

    def test_reused_report_does_not_requeue_readers_when_files_did_not_change(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        (self.worker / 'src/other.rs').write_text('pub fn other() {}\n')
        worker['pending'] = ['src/other.rs']
        worker['inputs']['src/lib.rs'] = pipeline.fingerprint(self.worker, ['src/lib.rs', 'src/other.rs'])
        cached = {'inputs': pipeline.fingerprint(self.worker, ['src/other.rs']),
                  'changes': {'src/other.rs': {'change': 'MODIFIED'}},
                  'unresolved': [], 'findings': []}
        with patch.object(pipeline, 'review_one', return_value=cached) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(review.call_count, 1)
        self.assertEqual(worker['pending'], [])

    def test_cross_file_context_changes_do_not_create_cycles_or_block_assigned_tasks(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        names = ['src/a.rs', 'src/b.rs', 'src/c.rs']
        for name in names:
            (self.worker / name).write_text('pub fn value() {}\n')
        worker.update(pending=list(names), done=[])
        counts = {name: 0 for name in names}
        def review(tree, path, *args, **kwargs):
            counts[path] += 1
            other = names[1] if path == names[0] else names[0]
            if path != names[2]:
                (tree / other).write_text(f'// context changed by {path}\npub fn value() {{}}\n')
            return {'inputs': pipeline.fingerprint(tree, [path, other]),
                    'changes': {other: {'change': 'MODIFIED'}} if path != names[2] else {},
                    'unresolved': [], 'findings': []}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(counts, dict.fromkeys(names, 1))
        self.assertEqual(worker['pending'], [])
        self.assertEqual(worker['errors'], {})

    def test_incomplete_session_prints_blocking_reason_and_nonzero_exit(self):
        self.legacy(self.result(unresolved=[{'id': 'DOC-001'}]))
        session = pipeline.read_legacy_session(self.run)
        session['workers'][0]['errors']['src/lib.rs'] = '续审未收敛：已审查 3 次'
        output = io.StringIO()
        with redirect_stdout(output), patch.object(pipeline, '_worker'), \
             patch.object(pipeline, 'write_back', side_effect=AssertionError('未完成不能合并')):
            code = pipeline.execute_session(session, self.run)
        self.assertEqual(code, 1)
        self.assertIn('退出码 1', output.getvalue())
        self.assertIn('原因：续审未收敛：已审查 3 次', output.getvalue())
        self.assertIn('剩余 1 个任务', output.getvalue())
        self.assertNotIn("个任务：['", output.getvalue())

    def test_context_only_legacy_pending_recovers_without_agent_call(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[])
        pipeline.save_session(self.run, session)
        loaded = pipeline.load_session(self.run)
        with patch.object(pipeline, 'review_one') as review:
            pipeline._worker(loaded, loaded['workers'][0], self.run, threading.Lock(), None, None, 'fix')
        review.assert_not_called()
        self.assertEqual(loaded['workers'][0]['pending'], [])

    def test_recorded_semantic_findings_request_fix_directly(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        worker.update(pending=['src/lib.rs'], done=[])
        finding = {'id': 'DOC-001', 'path': 'src/lib.rs', 'evidence': 'recorded unresolved'}
        worker['findings']['src/lib.rs'] = [finding]
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        review.assert_called_once()
        self.assertEqual(review.call_args.kwargs['mode'], 'fix')
        self.assertEqual(review.call_args.kwargs['repair_findings'], [finding])
        self.assertEqual(worker['findings'], {})

    def test_fix_findings_trigger_followup_with_previous_evidence(self):
        self.legacy(self.result(unresolved=[{'id': 'METHOD-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        finding = {'id': 'METHOD-001', 'path': 'src/lib.rs', 'evidence': '方法顺序交错'}
        calls = []
        def review(tree, path, *args, **kwargs):
            calls.append(kwargs)
            findings = [finding] if len(calls) == 1 else []
            if not findings:
                (tree / path).write_text('/// Fixed.\npub fn example() {}\n')
            return {'inputs': pipeline.fingerprint(tree, [path]),
                    'changes': {path: {'change': 'MODIFIED'}} if not findings else {},
                    'unresolved': findings, 'findings': findings}
        import threading
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(len(calls), 2)
        self.assertEqual([call['mode'] for call in calls], ['fix', 'fix'])
        self.assertEqual(calls[1]['repair_findings'], [finding])
        self.assertEqual(worker['pending'], [])
        self.assertEqual(worker['errors'], {})
        self.assertEqual(worker['findings'], {})
        self.assertIn('src/lib.rs', worker['approved'])

    def test_resume_known_findings_goes_directly_to_fix(self):
        import threading
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        findings = [{'id': 'METHOD-001', 'path': 'src/lib.rs', 'evidence': '未修正'}]
        session['workers'][0]['findings']['src/lib.rs'] = findings
        pipeline.save_session(self.run, session)
        session = pipeline.load_session(self.run)
        worker = session['workers'][0]
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': [], 'findings': []}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(review.call_count, 1)
        self.assertEqual(review.call_args.kwargs['mode'], 'fix')
        self.assertEqual(review.call_args.kwargs['repair_findings'], findings)
        self.assertEqual(worker['findings'], {})

    def test_repeated_findings_without_changes_block_merge_but_allow_later_tasks(self):
        self.legacy(self.result(unresolved=[{'id': 'METHOD-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        (self.worker / 'src/other.rs').write_text('pub fn other() {}\n')
        worker['pending'].append('src/other.rs')
        calls = []
        def review(tree, path, *args, **kwargs):
            calls.append(path)
            findings = ([{'id': 'METHOD-001', 'path': path, 'evidence': f'未修正 {len(calls)}'}]
                        if path == 'src/lib.rs' else [])
            return {'inputs': pipeline.fingerprint(tree, [path]), 'changes': {},
                    'unresolved': findings, 'findings': findings}
        with patch.object(pipeline, 'review_one', side_effect=review), \
             patch.object(pipeline, 'merge_into_tree', side_effect=AssertionError('未修正不能合并')):
            self.assertEqual(pipeline.execute_session(session, self.run), 1)
        self.assertEqual(calls.count('src/lib.rs'), 2)
        self.assertIn('src/other.rs', worker['done'])
        self.assertNotIn('src/lib.rs', worker['done'])
        self.assertEqual(worker['pending'], ['src/lib.rs'])
        self.assertIn('无进展', worker['errors']['src/lib.rs'])
        self.assertEqual(session['phase'], 'incomplete')

    def test_findings_with_edits_stop_after_initial_attempt_and_three_retries(self):
        import threading
        self.legacy(self.result(unresolved=[{'id': 'METHOD-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        calls = []
        def review(tree, path, *args, **kwargs):
            calls.append(kwargs['mode'])
            (tree / path).write_text(f'// edit {len(calls)}\npub fn example() {{}}\n')
            findings = [{'id': 'METHOD-001', 'path': path, 'evidence': '仍未修正'}]
            return {'inputs': pipeline.fingerprint(tree, [path]),
                    'changes': {path: {'change': 'MODIFIED'}},
                    'unresolved': findings, 'findings': findings}
        with patch.object(pipeline, 'review_one', side_effect=review):
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'fix')
        self.assertEqual(calls, ['fix'] * 4)
        self.assertEqual(worker['pending'], ['src/lib.rs'])
        self.assertIn('3 次', worker['errors']['src/lib.rs'])
        self.assertIn('METHOD-001', worker['errors']['src/lib.rs'])
        self.assertIn('仍未修正', worker['errors']['src/lib.rs'])
        self.assertIn('审查记录：', worker['errors']['src/lib.rs'])
        self.assertIn('src/lib.rs', worker['approved'])

    def test_readonly_findings_do_not_trigger_repair(self):
        import threading
        self.legacy(self.result(unresolved=[{'id': 'METHOD-001'}]))
        session = pipeline.read_legacy_session(self.run)
        worker = session['workers'][0]
        findings = [{'id': 'METHOD-001', 'path': 'src/lib.rs', 'evidence': '未修正'}]
        with patch.object(pipeline, 'review_one', return_value={
                'inputs': {}, 'changes': {}, 'unresolved': findings, 'findings': findings}) as review:
            pipeline._worker(session, worker, self.run, threading.Lock(), None, None, 'review')
        self.assertEqual(review.call_count, 1)
        self.assertEqual(review.call_args.kwargs['mode'], 'review')
        self.assertEqual(worker['pending'], [])
        self.assertEqual(worker['findings']['src/lib.rs'], findings)

    def test_latest_legacy_result_wins_even_when_older_raw_is_missing(self):
        self.legacy(self.result())
        latest = self.result(unresolved=[{'id': 'DOC-001', 'path': 'src/lib.rs', 'evidence': 'new pending'}])
        (self.run / 'logs/worker-1/session-0002.json').write_text(json.dumps(latest))
        loaded = pipeline.read_legacy_session(self.run)
        self.assertEqual(loaded['workers'][0]['pending'], ['src/lib.rs'])

    def test_resume_preserves_review_mode(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        session['mode'] = 'review'
        pipeline.save_session(self.run, session)
        with patch.object(pipeline, 'finalize_style', side_effect=AssertionError('readonly alignment')), \
             patch.object(pipeline, 'write_back', side_effect=AssertionError('readonly writeback')):
            self.assertEqual(pipeline.main(['--resume', str(self.run)]), 0)

    def test_resume_retries_only_unresolved_worker_paths_in_same_stage(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        (self.worker / 'src/lib.rs').write_text('/// Styled.\npub fn example() {}\n')
        session['workers'][0]['approved'].append('src/new.rs')
        (self.worker / 'src/new.rs').write_text('pub fn new() {}\n')
        observed = []
        def merge(destination, source, head, runtime, paths, **kwargs):
            observed.append((str(destination), set(paths)))
            return {'conflict_paths': ['src/new.rs'] if len(observed) == 1 else [],
                    'applied_paths': ['src/lib.rs'], 'artifacts': str(runtime)}
        with patch.object(pipeline, 'merge_into_tree', side_effect=merge), \
             patch.object(pipeline, 'finalize_style', return_value={'ok': True}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.execute_session(session, self.run), 1)
            session = json.loads((self.run / pipeline.SESSION).read_text())
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
        self.assertEqual(observed[0][0], observed[1][0])
        self.assertEqual(observed[1][1], {'src/new.rs'})

    def test_alignment_receives_isolated_sibling_dependency_on_resume(self):
        self.legacy(self.result())
        dependency = self.repo.parent / 'dependency'
        dependency.mkdir()
        (dependency / 'Cargo.toml').write_text('[package]\nname="dep"\nversion="0.1.0"\n')
        (dependency / 'lib.rs').write_text('// original\n')
        for tree in (self.integration, self.worker):
            manifest = tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text() + '[dependencies]\ndep={path="../dependency"}\n')
        session = pipeline.read_legacy_session(self.run)
        def finalize(tree, runtime, paths, **kwargs):
            if kwargs.get('alignment') is False:
                return {'ok': True}
            copied = tree.parent / 'dependency'
            self.assertFalse(copied.is_symlink())
            self.assertTrue((copied / 'Cargo.toml').is_file())
            (copied / 'lib.rs').write_text('// formatted\n')
            kwargs['prepare_environment']()
            self.assertEqual((dependency / 'lib.rs').read_text(), '// original\n')
            return {'ok': True}
        with patch.object(pipeline, 'finalize_style', side_effect=finalize) as check, \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
            self.assertEqual(check.call_count, 2)

    def test_dependency_source_repair_is_validated_and_merged_into_dirty_original(self):
        self.legacy(self.result())
        dependency = self.repo.parent / 'dependency'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="dep"\nversion="0.1.0"\nedition="2021"\n')
        content = '// original\n' + ''.join(f'// line {i}\n' for i in range(15)) + 'pub fn value() -> u8 { missing }\n'
        source = dependency / 'src/lib.rs'
        source.write_text(content)
        git(dependency, 'init', '-q')
        git(dependency, 'config', 'user.name', 'Test')
        git(dependency, 'config', 'user.email', 'test@example.com')
        git(dependency, 'add', '.')
        git(dependency, 'commit', '-qm', 'dependency')
        source.write_text(content.replace('// original', '// staged'))
        git(dependency, 'add', 'src/lib.rs')
        head = git(dependency, 'rev-parse', 'HEAD')
        staged = git(dependency, 'diff', '--cached', '--binary')
        for tree in (self.integration, self.worker):
            manifest = tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text() + '[dependencies]\ndep={path="../dependency"}\n')
        infra = self.integration / '.infra/bin'
        infra.mkdir(parents=True)
        align = infra / 'align-ci.sh'
        align.write_text('#!/bin/sh\ncargo check --offline --all-targets\n')
        align.chmod(0o755)
        session = pipeline.read_legacy_session(self.run)
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            snapshot = self.run / 'dependency/src/lib.rs'
            self.assertIn(str(snapshot.parent.parent), prompt)
            snapshot.write_text(snapshot.read_text().replace('missing', '42'))
            source.write_text(source.read_text().replace('// staged', '// staged\n// later edit'))
            log.write_text('fixed local dependency')
            return subprocess.CompletedProcess(command, 0)
        with patch.object(pipeline, 'run_codex', side_effect=agent):
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
        self.assertEqual(len(calls), 1)
        self.assertIn('42', source.read_text())
        self.assertIn('// later edit', source.read_text())
        self.assertEqual(git(dependency, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(dependency, 'diff', '--cached', '--binary'), staged)
        self.assertTrue(session['local_dependency_repairs'])
        self.assertTrue(session['dependency_merge_results'])

    def test_dependency_conflict_preserves_repairs_and_resume_retries_before_project(self):
        self.legacy(self.result())
        dependency = self.repo.parent / 'dependency'
        dependency.mkdir()
        (dependency / 'Cargo.toml').write_text('[package]\nname="dep"\nversion="0.1.0"\n')
        (dependency / 'lib.rs').write_text('pub fn before() {}\n')
        for tree in (self.integration, self.worker):
            manifest = tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text() + '[dependencies]\ndep={path="../dependency"}\n')
        session = pipeline.read_legacy_session(self.run)
        def finalize(tree, *args, **kwargs):
            if kwargs.get('alignment', True):
                (self.run / 'dependency/lib.rs').write_text('pub fn repaired() {}\n')
            return {'ok': True}
        calls = []
        def writeback(repo, source, head, runtime, paths, **kwargs):
            calls.append(str(repo))
            failed = len(calls) == 1
            return {'conflict_paths': ['lib.rs'] if failed else [],
                    'applied_paths': [], 'artifacts': str(runtime)}
        with patch.object(pipeline, 'finalize_style', side_effect=finalize) as check, \
             patch.object(pipeline, 'write_back', side_effect=writeback):
            self.assertEqual(pipeline.execute_session(session, self.run), 1)
            self.assertEqual(calls, [str(dependency)])
            session = json.loads((self.run / pipeline.SESSION).read_text())
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
            self.assertEqual(check.call_count, 2)
        self.assertEqual(calls, [str(dependency), str(dependency), str(self.repo)])
        self.assertEqual((self.run / 'dependency/lib.rs').read_text(), 'pub fn repaired() {}\n')

    def test_environment_exception_reports_phase_runtime_and_preserves_review_progress(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        before_done = list(session['workers'][0]['done'])
        output = io.StringIO()
        with patch.object(pipeline, 'DependencyRepairs') as manager, \
             redirect_stdout(output):
            manager.return_value.prepare.side_effect = ValueError('fixture dependency unavailable')
            code = pipeline.execute_session(session, self.run)
        self.assertEqual(code, 1)
        text = output.getvalue()
        self.assertIn('fixture dependency unavailable', text)
        self.assertIn('preparing-dependencies', text)
        self.assertIn('--resume', text)
        self.assertIn(str(self.run), text)
        saved = json.loads((self.run / pipeline.SESSION).read_text())
        self.assertEqual(saved['phase'], 'incomplete')
        self.assertEqual(saved['workers'][0]['done'], before_done)
        self.assertEqual(saved['last_failure']['phase'], 'preparing-dependencies')
        self.assertTrue(Path(saved['last_failure']['log']).is_file())

    def test_reintegration_does_not_resurrect_withdrawn_worker_patch(self):
        self.legacy(self.result())
        (self.worker / 'src/lib.rs').write_text('/// Styled.\npub fn example() {}\n')
        session = pipeline.read_legacy_session(self.run)
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}):
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
            (self.worker / 'src/lib.rs').write_text('pub fn example() {}\n')
            session['integrated_fingerprint'] = 'invalidated'
            session['phase'] = 'reviewing'
            self.assertEqual(pipeline.execute_session(session, self.run), 0)
        self.assertEqual((Path(session['integration']) / 'src/lib.rs').read_text(), 'pub fn example() {}\n')

    def test_git_common_directory_must_match_original_repo(self):
        clone = self.run / 'worker-2'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(clone)], check=True)
        with self.assertRaisesRegex(ValueError, '原始仓库'):
            pipeline._validate_tree(self.run, clone, self.head, worker=True, repo=self.repo)

    def test_dependency_repairs_survive_failed_finalization_and_resume(self):
        self.legacy(self.result())
        session = pipeline.read_legacy_session(self.run)
        def fail(tree, *args, **kwargs):
            manifest = tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text() + '[dependencies]\nexternal="0.2"\n')
            return {'ok': False, 'dependency_paths': ['Cargo.toml']}
        with patch.object(pipeline, 'finalize_style', side_effect=fail):
            self.assertEqual(pipeline.execute_session(session, self.run), 1)
        resumed = pipeline.load_session(self.run)
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True, 'dependency_paths': []}), \
             patch.object(pipeline, 'write_back', return_value={'applied_paths': [], 'conflict_paths': []}) as write:
            self.assertEqual(pipeline.execute_session(resumed, self.run), 0)
        self.assertIn('Cargo.toml', write.call_args.args[4])

    def test_real_dependency_repair_is_validated_and_merged_without_changing_original_index(self):
        (self.repo / 'Cargo.toml').write_text((self.repo / 'Cargo.toml').read_text()
                                            + '[dependencies]\nexternal="0.1"\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        align = infra / 'align-ci.sh'
        align.write_text('#!/bin/sh\nprintf "fixture lock\\n" > Cargo.lock\n'
                         'grep -q \'external="0.2"\' Cargo.toml\n')
        align.chmod(0o755)
        runtime = self.root / 'dependency-run'
        runtime.mkdir()
        session = pipeline.new_session(self.repo, ['src/lib.rs'], runtime, 1)
        worker = session['workers'][0]
        worker['pending'] = []
        worker['done'] = ['src/lib.rs']
        def repair(command, log, prompt, env):
            tree = Path(command[command.index('-C') + 1])
            manifest = tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text().replace('external="0.1"', 'external="0.2"'))
            if '--output-schema' in command:
                output = Path(command[command.index('--output-last-message') + 1])
                output.write_text(json.dumps({'conflicts': [{'path': 'Cargo.toml', 'resolution': 'merge',
                    'evidence': '保留原有依赖并应用兼容版本修正', 'module_evidence': '依赖声明',
                    'reference_evidence': '当前和修正后均使用同一依赖', 'public_api_evidence': '无 API 变更'}],
                    'changed_paths': [{'path': 'Cargo.toml', 'reason': '合并必要兼容性修正'}], 'unresolved': []}))
            log.write_text('dependency compatibility repaired\n')
            return subprocess.CompletedProcess(command, 0)
        with patch.object(pipeline, 'run_codex', side_effect=repair):
            self.assertEqual(pipeline.execute_session(session, runtime), 0)
        self.assertIn('external="0.2"', (self.repo / 'Cargo.toml').read_text())
        self.assertEqual((self.repo / 'Cargo.lock').read_text(), 'fixture lock\n')
        self.assertFalse(git(self.repo, 'diff', '--cached'))

    def test_validation_cache_tracks_unchanged_dependency_inputs(self):
        before = pipeline._checked_inputs(self.integration, [])
        manifest = self.integration / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nexternal="0.2"\n')
        self.assertNotEqual(before, pipeline._checked_inputs(self.integration, []))

    def test_fresh_execution_preserves_dirty_context_and_uses_no_cargo(self):
        import rust_style_review_engine as engine
        import rust_style_review_state as state
        events = self.root / 'events'
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        script = infra / 'align-ci.sh'
        script.write_text('#!/bin/sh\necho alignment >> "$STYLE_TEST_EVENTS"\nexit 0\n')
        script.chmod(0o755)
        manifest = self.repo / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nnonexistent_dependency="=999.0.0"\n')
        current_manifest = manifest.read_bytes()
        runtime = self.root / 'fresh'
        runtime.mkdir()
        session = pipeline.new_session(self.repo, ['src/lib.rs'], runtime, 1)
        def agent(command, log, prompt, env):
            self.assertIn('不运行 Cargo', prompt)
            events.write_text('review\n')
            tree = Path(command[command.index('-C') + 1])
            (tree / 'src/lib.rs').write_text('/// Example.\npub fn example() {}\n')
            result = {'main_file': 'src/lib.rs', 'rules': [
                {'id': rule, 'status': 'N/A' if rule == 'VERIFY-001' else 'PASS', 'evidence': 'checked'}
                for rule in sorted(state.rule_ids())], 'inline_tests': [], 'read_paths': ['src/lib.rs'],
                'changed_paths': [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '文档'}],
                'unresolved': [], 'validations': []}
            Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(result))
            log.write_text('reviewed')
            return subprocess.CompletedProcess(command, 0)
        original_run = subprocess.run
        commands = []
        def process(command, *args, **kwargs):
            commands.append(command)
            self.assertNotEqual(Path(command[0]).name, 'cargo')
            return original_run(command, *args, **kwargs)
        env = dict(os.environ, STYLE_TEST_EVENTS=str(events))
        with patch.object(pipeline, 'run_codex', side_effect=agent), \
             patch('subprocess.run', side_effect=process):
            self.assertEqual(pipeline.execute_session(session, runtime, env=env), 0)
        self.assertEqual(events.read_text(), 'review\nalignment\n')
        self.assertIn('/// Example.', (self.repo / 'src/lib.rs').read_text())
        self.assertEqual(manifest.read_bytes(), current_manifest)
        self.assertTrue(any(command[0] == 'rustc' for command in commands))
        self.assertFalse(git(self.repo, 'diff', '--cached'))

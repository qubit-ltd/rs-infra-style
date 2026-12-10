"""Coordinator convergence regressions; no analyzer executable or model calls."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_pipeline as pipeline


def git(tree, *args):
    return subprocess.check_output(['git', '-C', str(tree), *args], stderr=subprocess.PIPE)


def diagnostic(path):
    return dict(rule_id='DOC-001', check_id='header', severity='error', path=path,
                line=1, column=1, message='missing header', evidence='missing', help='add')


def clean():
    return dict(diagnostics=[], coverage=[], blocked=[])


class RoundsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo, self.runtime = root / 'repo', root / 'run'
        self.repo.mkdir()
        self.runtime.mkdir()
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        (self.repo / 'src').mkdir()
        for path in ['a', 'b']:
            (self.repo / f'src/{path}.rs').write_text(f'pub fn {path}() {{}}\n')
        (self.repo / 'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.1.0"\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'fixture')
        self.head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.integration = self.runtime / 'integration'
        git(self.repo, 'worktree', 'add', '--detach', str(self.integration), self.head)
        self.worker = dict(tree=str(self.integration), pending=[], done=['src/a.rs', 'src/b.rs'],
                           approved=[], inputs={}, findings={}, errors={})
        self.session = dict(version=3, repo=str(self.repo), head=self.head,
                            integration=str(self.integration), workers=[self.worker], parallel=2)
        context = patch.object(pipeline, '_check_review_context')
        context.start()
        self.addCleanup(context.stop)
        analyzer = patch.object(pipeline.mechanical, 'analyze', return_value=clean())
        self.analyze = analyzer.start()
        self.addCleanup(analyzer.stop)
        files = patch.object(pipeline, 'rust_files', side_effect=lambda tree: sorted(
            p.relative_to(tree).as_posix() for p in (tree / 'src').glob('*.rs')))
        files.start()
        self.addCleanup(files.stop)

    def test_zero_errors_never_reopens_context_or_old_pending_in_both_modes(self):
        for selection in ['all', 'analyzer_errors']:
            with self.subTest(selection=selection):
                self.session['selection_mode'] = selection
                self.session['initial_scan_paths'] = ['src/a.rs', 'src/b.rs']
                self.worker['inputs'] = {'src/a.rs': {'src/a.rs': 'old', 'Cargo.toml': 'old'}}
                self.session['integration_review_worker'] = dict(tree=str(self.integration),
                    pending=['src/a.rs'], done=[], approved=[], inputs={}, findings={}, errors={})
                with patch.object(pipeline, '_worker') as worker:
                    pipeline._integration_review(self.session, self.runtime, self.integration,
                        changed=['src/a.rs'], dependency_context={'changed': True})
                worker.assert_not_called()

    def test_attempt_budget_survives_resume_and_source_changes(self):
        self.worker.update(pending=['src/a.rs'], done=[])
        finding = dict(id='DOC-001', path='src/a.rs', evidence='semantic unresolved')
        result = dict(inputs={}, changes={}, findings=[finding], unresolved=[finding])
        with patch.dict(os.environ, {'RUST_STYLE_REVIEW_MAX_RETRIES': '0'}), \
             patch.object(pipeline, 'review_one', return_value=result) as review:
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
            (self.integration / 'src/a.rs').write_text('pub fn changed() {}\n')
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
        self.assertEqual(review.call_count, 1)
        self.assertEqual(self.session['task_attempts']['src/a.rs'], 1)

    def test_worker_does_not_assign_new_or_other_workers_error_tasks(self):
        self.worker.update(pending=['src/a.rs'], done=[])
        self.session['workers'].append(dict(tree='unused', pending=['src/b.rs'], done=[], approved=[], errors={}, findings={}))
        def review(tree, path, *args, **kwargs):
            (tree / 'src/new.rs').write_text('pub fn new() {}\n')
            return dict(inputs={}, changes={'src/new.rs': {'change': 'ADDED'}}, findings=[], unresolved=[])
        self.analyze.return_value = dict(clean(), diagnostics=[diagnostic('src/b.rs'), diagnostic('src/new.rs')])
        with patch.object(pipeline, 'review_one', side_effect=review) as call:
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.worker['pending'], [])
        self.assertEqual(self.worker['approved'], ['src/new.rs'])

    def test_readonly_review_calls_each_initial_task_once_even_with_findings(self):
        self.worker.update(pending=['src/a.rs'], done=[])
        finding = dict(id='DOC-001', path='src/a.rs', evidence='unresolved')
        with patch.object(pipeline, 'review_one', return_value=dict(
                inputs={}, changes={}, findings=[finding], unresolved=[finding])) as review:
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'review')
        self.assertEqual(review.call_count, 1)
        self.assertEqual(self.worker['done'], ['src/a.rs'])
        self.assertTrue(self.worker['findings'])

    def test_parallel_second_round_uses_latest_uncommitted_base(self):
        barrier = threading.Barrier(2)
        calls = []
        guard = threading.Lock()
        def analyze(tree, paths, *args, **kwargs):
            return dict(clean(), diagnostics=[diagnostic(path) for path in paths
                if (tree / path).is_file() and '// fixed' not in (tree / path).read_text()])
        self.analyze.side_effect = analyze
        def review(tree, path, *args, **kwargs):
            barrier.wait(timeout=5)
            with guard:
                calls.append((path, kwargs['mode']))
            text = (tree / path).read_text()
            (tree / path).write_text(text + '// fixed\n')
            changes = {path: {'change': 'MODIFIED'}}
            if path in ['src/a.rs', 'src/b.rs']:
                fresh = 'src/c.rs' if path == 'src/a.rs' else 'src/d.rs'
                (tree / fresh).write_text('pub fn fresh() {}\n')
                changes[fresh] = {'change': 'ADDED'}
            else:
                prior = 'src/a.rs' if path == 'src/c.rs' else 'src/b.rs'
                self.assertIn('// fixed', (tree / prior).read_text())
                (tree / prior).write_text((tree / prior).read_text() + '// second round\n')
                changes[prior] = {'change': 'MODIFIED'}
            return dict(inputs={}, changes=changes, findings=[], unresolved=[])
        # Dirty project files must survive into both round snapshots and final integration.
        (self.integration / 'notes.txt').write_text('uncommitted caller data\n')
        (self.integration / 'src/a.rs').write_text('pub fn a() {}\n// caller change\n')
        with patch.dict(os.environ, {'RUST_STYLE_REVIEW_MAX_RETRIES': '0'}), \
             patch.object(pipeline, 'review_one', side_effect=review), \
             patch.object(pipeline, 'run_codex', side_effect=AssertionError('unexpected real conflict call')):
            pipeline._integration_review(self.session, self.runtime, self.integration)
        state = self.session['repair_coordinator']
        self.assertEqual(state['rounds'], 2)
        self.assertEqual(len(state['completed'][1]['workers']), 2)
        self.assertEqual(len(calls), 4)
        for name in ['a', 'b']:
            text = (self.integration / f'src/{name}.rs').read_text()
            self.assertIn('// fixed', text)
            self.assertIn('// second round', text)
        self.assertIn('// caller change', (self.integration / 'src/a.rs').read_text())
        second_base = Path(state['completed'][1]['base_tree'])
        self.assertIn('// fixed', (second_base / 'src/a.rs').read_text())
        self.assertEqual((second_base / 'notes.txt').read_text(), 'uncommitted caller data\n')

    def test_repeated_diagnostic_source_state_stops_before_next_round(self):
        self.analyze.return_value = dict(clean(), diagnostics=[diagnostic('src/a.rs')])
        # Isolate coordinator progress handling from worker retries.
        with patch.object(pipeline, '_run_repair_round', side_effect=lambda session, runtime, tree, state, **kw:
                          state.pop('current', None)), \
             patch.object(pipeline, 'review_one') as review:
            with self.assertRaisesRegex(RuntimeError, '无进展'):
                pipeline._integration_review(self.session, self.runtime, self.integration)
        self.assertEqual(self.session['repair_coordinator']['rounds'], 1)
        review.assert_not_called()
        # Resume cannot acquire a fresh round budget for the exact same state.
        with self.assertRaisesRegex(RuntimeError, '无进展'):
            pipeline._integration_review(self.session, self.runtime, self.integration)
        self.assertEqual(self.session['repair_coordinator']['rounds'], 1)

    def test_alignment_introduced_error_is_repaired_then_verified_again(self):
        self.analyze.side_effect = lambda tree, paths, *a, **kw: dict(clean(), diagnostics=[
            diagnostic(path) for path in paths if 'BROKEN' in (tree / path).read_text()])
        def align(tree, *args, **kwargs):
            if align.calls == 0:
                (tree / 'src/a.rs').write_text('pub fn a() {}\n// BROKEN\n')
            align.calls += 1
            return dict(ok=True, commands=[])
        align.calls = 0
        def review(tree, path, *args, **kwargs):
            (tree / path).write_text('pub fn a() {}\n// repaired\n')
            return dict(inputs={}, changes={path: {'change': 'MODIFIED'}}, findings=[], unresolved=[])
        with patch.object(pipeline, 'finalize_style', side_effect=align), \
             patch.object(pipeline, 'review_one', side_effect=review) as call:
            report = pipeline._settle_integrated_style(self.session, self.integration, self.runtime,
                set(), model=None, env=None, skip_alignment=False,
                prepare_environment=lambda: {}, dependency_repairs=None)
        self.assertTrue(report['ok'])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(align.calls, 2)
        self.assertEqual(self.session['integration_analysis']['diagnostics'], [])

    def test_resume_merges_completed_current_round_without_repeating_agent(self):
        state = self.session.setdefault('repair_coordinator', dict(version=1, rounds=0, seen=[], completed=[]))
        current = pipeline._round_workers(self.session, self.runtime, self.integration,
                                          {'src/a.rs'}, {}, state)
        worker = current['workers'][0]
        worker_tree = Path(worker['tree'])
        (worker_tree / 'src/a.rs').write_text('pub fn a() {}\n// repaired\n')
        worker.update(pending=[], done=['src/a.rs'], approved=['src/a.rs'])
        self.session['task_attempts'] = {'src/a.rs': 1}
        (self.integration / 'src/b.rs').write_text('pub fn b() {}\n// later integration edit\n')
        pipeline.save_session(self.runtime, self.session)
        import json
        resumed = json.loads((self.runtime / pipeline.SESSION).read_text())
        with patch.object(pipeline, 'review_one') as review:
            pipeline._integration_review(resumed, self.runtime, self.integration)
        review.assert_not_called()
        self.assertNotIn('current', resumed['repair_coordinator'])
        self.assertIn('// repaired', (self.integration / 'src/a.rs').read_text())
        self.assertIn('// later integration edit', (self.integration / 'src/b.rs').read_text())
        self.assertEqual(resumed['task_attempts']['src/a.rs'], 1)

    def test_persisted_global_round_bound_stops_changed_diagnostics(self):
        self.session['repair_coordinator'] = dict(version=1, rounds=16, seen=['other-state'], completed=[])
        self.analyze.return_value = dict(clean(), diagnostics=[diagnostic('src/b.rs')])
        with patch.object(pipeline, '_round_workers') as workers, \
             patch.object(pipeline, 'review_one') as review:
            with self.assertRaisesRegex(RuntimeError, '16'):
                pipeline._integration_review(self.session, self.runtime, self.integration)
        workers.assert_not_called()
        review.assert_not_called()

    def test_blocked_coordinator_analysis_never_dispatches_workers(self):
        self.analyze.return_value = dict(clean(), exit_code=2, blocked=[dict(reason='tool unavailable')])
        with patch.object(pipeline, '_round_workers') as workers:
            with self.assertRaisesRegex(RuntimeError, '分析未完成'):
                pipeline._integration_review(self.session, self.runtime, self.integration)
        workers.assert_not_called()

    def test_missing_semantic_pending_is_not_discarded_by_other_repairs(self):
        self.session['integration_review_worker'] = dict(tree=str(self.integration), pending=['src/missing.rs'],
            findings={'src/missing.rs': [dict(id='DOC-001', evidence='unresolved')]},
            approved=[], errors={}, done=[], inputs={})
        self.analyze.return_value = dict(clean(), diagnostics=[diagnostic('src/a.rs')])
        with patch.object(pipeline, '_round_workers') as workers:
            with self.assertRaisesRegex(RuntimeError, '语义任务'):
                pipeline._integration_review(self.session, self.runtime, self.integration)
        workers.assert_not_called()

    def test_completed_initial_worker_never_scans_stale_tree_on_resume(self):
        self.analyze.return_value = dict(clean(), exit_code=2, blocked=[dict(reason='stale worker')])
        with patch.object(pipeline, 'review_one') as review:
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
        self.analyze.assert_not_called()
        review.assert_not_called()
        self.assertEqual(self.worker['done'], ['src/a.rs', 'src/b.rs'])

    def test_semantic_no_progress_blocks_identical_state_and_unchanged_resume(self):
        self.worker.update(pending=['src/a.rs'], done=[])
        finding = dict(id='DOC-001', path='src/a.rs', evidence='semantic unresolved')
        result = dict(inputs={}, changes={}, findings=[finding], unresolved=[finding])
        with patch.dict(os.environ, {'RUST_STYLE_REVIEW_MAX_RETRIES': '3'}), \
             patch.object(pipeline, 'review_one', return_value=result) as review:
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 2)
            import json
            self.session = json.loads((self.runtime / pipeline.SESSION).read_text())
            self.worker = self.session['workers'][0]
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
            self.assertEqual(review.call_count, 2)
            (self.integration / 'src/a.rs').write_text('pub fn a() {}\n// manual source progress\n')
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
        self.assertEqual(review.call_count, 3)
        self.assertEqual(self.session['task_attempts']['src/a.rs'], 3)
        self.assertEqual(self.worker['pending'], ['src/a.rs'])
        self.assertIn('无进展', self.worker['errors']['src/a.rs'])

    def test_round_baseline_tampering_stops_before_merge(self):
        state = self.session.setdefault('repair_coordinator', dict(version=1, rounds=0, seen=[], completed=[]))
        current = pipeline._round_workers(self.session, self.runtime, self.integration,
                                          {'src/a.rs'}, {}, state)
        current['phase'] = 'merging'
        (Path(current['base_tree']) / 'src/a.rs').write_text('tampered baseline\n')
        with patch.object(pipeline, 'merge_into_tree') as merge:
            with self.assertRaisesRegex(RuntimeError, '基线内容已变化'):
                pipeline._run_repair_round(self.session, self.runtime, self.integration, state, model=None, env=None)
        merge.assert_not_called()

    def test_round_resume_rejects_corrupted_accepted_report(self):
        self.session.update(workers=[], phase='alignment', rules_digest='rules', rules_source={})
        state = self.session.setdefault('repair_coordinator', dict(version=1, rounds=0, seen=[], completed=[]))
        current = pipeline._round_workers(self.session, self.runtime, self.integration,
                                          {'src/a.rs'}, {}, state)
        worker = current['workers'][0]
        worker.update(pending=[], done=['src/a.rs'])
        current['phase'] = 'merging'
        logs = self.runtime / 'logs' / Path(worker['tree']).name / 'v3'
        logs.mkdir(parents=True)
        (logs / 'task-0001.accepted.json').write_text('{corrupt')
        pipeline.save_session(self.runtime, self.session)
        with patch.object(pipeline.standard_source, 'prepare'), \
             patch.object(pipeline.standard_source, 'digest', return_value='rules'), \
             patch.object(pipeline.standard_source, 'provenance', return_value={}), \
             patch.object(pipeline.standard_source, 'restore_inputs'):
            loaded = pipeline.load_session(self.runtime)
        resumed = loaded['repair_coordinator']['current']
        self.assertEqual(resumed['phase'], 'reviewing')
        self.assertEqual(resumed['workers'][0]['done'], [])
        self.assertEqual(resumed['workers'][0]['pending'], ['src/a.rs'])

    def test_completed_fix_resume_runs_coordinator_even_with_algorithm_marker(self):
        self.session.update(phase='completed', mode='fix', checked_fingerprint={
            '<repair-algorithm>': 'coordinator-rounds-v1'})
        with patch.object(pipeline.standard_source, 'prepare'), \
             patch.object(pipeline, 'load_session', return_value=self.session), \
             patch.object(pipeline, 'execute_session', return_value=0) as execute:
            self.assertEqual(pipeline.main(['--resume', str(self.runtime)]), 0)
        execute.assert_called_once()

    def test_partly_merged_round_with_corrupt_evidence_stops_before_agent(self):
        self.session.update(workers=[], phase='alignment', rules_digest='rules', rules_source={})
        state = self.session.setdefault('repair_coordinator', dict(version=1, rounds=0, seen=[], completed=[]))
        current = pipeline._round_workers(self.session, self.runtime, self.integration,
                                          {'src/a.rs', 'src/b.rs'}, {}, state)
        current.update(phase='merging', next_worker=1)
        for worker in current['workers']:
            worker.update(done=list(worker['pending']), pending=[])
        # An interrupted merge already accepted worker zero; its proof now disappeared.
        pipeline.save_session(self.runtime, self.session)
        with patch.object(pipeline.standard_source, 'prepare'), \
             patch.object(pipeline.standard_source, 'digest', return_value='rules'), \
             patch.object(pipeline.standard_source, 'provenance', return_value={}), \
             patch.object(pipeline.standard_source, 'restore_inputs'), \
             patch.object(pipeline, 'review_one') as review:
            with self.assertRaisesRegex(RuntimeError, '已合并轮次 worker 的接受记录失效'):
                pipeline.load_session(self.runtime)
        review.assert_not_called()

    def test_round_context_preflight_stops_before_worker_agent(self):
        self.analyze.return_value = dict(clean(), diagnostics=[diagnostic('src/a.rs')])
        with patch.object(pipeline, '_check_review_context', side_effect=RuntimeError('missing rust-src')), \
             patch.object(pipeline, '_worker') as worker:
            with self.assertRaisesRegex(RuntimeError, 'missing rust-src'):
                pipeline._integration_review(self.session, self.runtime, self.integration)
        worker.assert_not_called()
        self.assertIn('current', self.session['repair_coordinator'])

    def test_fix_worker_analyzer_scans_only_assigned_and_own_changed_rust(self):
        self.session.update(selection_mode='analyzer_errors', initial_scan_paths=['src/a.rs', 'src/b.rs'])
        self.worker.update(pending=['src/a.rs'], done=[])
        (self.integration / 'src/own.rs').write_text('pub fn own() {}\n')
        self.worker['approved'] = ['src/own.rs']
        with patch.object(pipeline, 'review_one', return_value=dict(
                inputs={}, changes={}, findings=[], unresolved=[])):
            pipeline._worker(self.session, self.worker, self.runtime, threading.Lock(), None, None, 'fix')
        for call in self.analyze.call_args_list:
            self.assertEqual(set(call.args[1]), {'src/a.rs', 'src/own.rs'})
        self.assertEqual(len(self.analyze.call_args_list), 2)

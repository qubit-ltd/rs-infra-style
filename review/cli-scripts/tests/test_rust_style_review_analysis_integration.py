"""Mechanical evidence and semantic-review integration regression cases."""
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_pipeline as pipeline


class AnalysisIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.tree = self.root / 'integration'
        (self.tree / 'src').mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        (self.tree / 'src/type.rs').write_text('pub struct Value;\n')
        (self.tree / 'src/caller.rs').write_text('pub fn value() -> u8 { 1 }\n')
        subprocess.run(['git', '-C', str(self.tree), 'add', 'src'], check=True)
        subprocess.run(['git', '-C', str(self.tree), '-c', 'user.name=Test',
                        '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture'],
                       check=True)
        self.runtime = self.root / 'reports'
        self.runtime.mkdir()
        self.session = {'workers': []}
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)
        save = patch.object(pipeline, 'save_session')
        save.start()
        self.addCleanup(save.stop)
        machine = patch.object(pipeline.mechanical, 'analyze', return_value={
            'diagnostics': [], 'coverage': [], 'blocked': [], 'report_path': '/analysis.json'})
        self.machine = machine.start()
        self.addCleanup(machine.stop)

    def settle(self):
        return pipeline._settle_integrated_style(
            self.session, self.tree, self.runtime, set(), model=None, env=None,
            skip_alignment=False, prepare_environment=None, dependency_repairs=None)

    def test_semantic_fix_after_alignment_requires_new_alignment(self):
        calls = []
        def finalize(*args, **kwargs):
            calls.append('alignment')
            return {'ok': True}
        def semantic(*args, **kwargs):
            calls.append('semantic')
            if calls.count('semantic') == 2:
                (self.tree / 'src/caller.rs').write_text('/// Returns a value.\npub fn value() -> u8 { 1 }\n')
        with patch.object(pipeline, 'finalize_style', side_effect=finalize), \
             patch.object(pipeline, '_integration_review', side_effect=semantic):
            self.assertTrue(self.settle()['ok'])
        self.assertEqual(calls.count('alignment'), 2)
        self.assertEqual(calls, ['semantic', 'alignment', 'semantic',
                                 'semantic', 'alignment', 'semantic'])

    def accepted_worker(self):
        worker = {'tree': str(self.tree), 'done': ['src/caller.rs'],
                  'pending': [], 'approved': [], 'inputs': {
                      'src/caller.rs': pipeline.fingerprint(
                          self.tree, ['src/caller.rs', 'src/type.rs'])}}
        self.session['workers'] = [worker]
        return worker

    def assert_clean_review(self, **kwargs):
        with patch.object(pipeline, '_worker') as worker, \
             patch.object(pipeline, '_round_workers') as rounds, \
             patch.object(pipeline, 'run_codex') as agent:
            pipeline._integration_review(self.session, self.runtime, self.tree, **kwargs)
        worker.assert_not_called()
        rounds.assert_not_called()
        agent.assert_not_called()
        self.assertEqual(self.session['repair_coordinator']['rounds'], 0)

    def test_dependency_change_during_alignment_does_not_recheck_caller(self):
        self.accepted_worker()
        old = {'dependency-snapshot': 'old-digest'}
        new = {'dependency-snapshot': 'new-digest'}
        self.session['semantic_dependency_environment'] = old
        environments = iter([old, new])
        before = pipeline.fingerprint(self.tree, pipeline.rust_files(self.tree))
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True}), \
             patch.object(pipeline, '_worker') as worker, \
             patch.object(pipeline, '_round_workers') as rounds, \
             patch.object(pipeline, 'run_codex') as agent:
            report = pipeline._settle_integrated_style(
                self.session, self.tree, self.runtime, set(), model=None, env=None,
                skip_alignment=False, prepare_environment=lambda: next(environments),
                dependency_repairs=None)
        self.assertTrue(report['ok'])
        worker.assert_not_called()
        rounds.assert_not_called()
        agent.assert_not_called()
        self.assertEqual(before, pipeline.fingerprint(self.tree, pipeline.rust_files(self.tree)))
        self.assertEqual(self.machine.call_count, 2)

    def test_resume_dependency_environment_change_does_not_launch_agents(self):
        for selection_mode in ('all', 'analyzer_errors'):
            with self.subTest(selection_mode=selection_mode):
                self.session = {'workers': [], 'selection_mode': selection_mode}
                self.accepted_worker()
                self.session['semantic_dependency_environment'] = {'dependency-snapshot': 'old'}
                for _ in range(2):
                    self.assert_clean_review(dependency_context={'dependency-snapshot': 'new'})
        self.assertEqual(self.machine.call_count, 4)

    def test_stale_context_pending_is_dropped_without_agent(self):
        self.accepted_worker()
        self.session['integration_review_worker'] = {
            'tree': str(self.tree), 'done': [], 'pending': ['src/caller.rs'],
            'approved': [], 'findings': {}, 'errors': {'src/caller.rs': 'old context'},
            'inputs': {}}
        self.assert_clean_review(dependency_context={'dependency-snapshot': 'new'})
        previous = self.session['integration_review_worker']
        self.assertEqual(previous['pending'], [])
        self.assertEqual(previous['errors'], {})

    def test_final_validation_stamp_binds_installed_style_configuration(self):
        style = self.tree / '.infra/style'
        style.mkdir(parents=True)
        for name in ('rustfmt.toml', 'exceptions.toml'):
            with self.subTest(name=name):
                config = style / name
                config.write_text('# original\n')
                before = pipeline._checked_inputs(self.tree, [])
                config.write_text('# changed\n')
                self.assertNotEqual(before, pipeline._checked_inputs(self.tree, []))

    def test_clean_alignment_changes_enter_analyzer_scope_without_agents(self):
        for selection_mode in ('all', 'analyzer_errors'):
            for change in ('created', 'changed', 'format', 'config'):
                with self.subTest(selection_mode=selection_mode, change=change):
                    self.session = {'workers': [], 'selection_mode': selection_mode}
                    self.accepted_worker()
                    (self.tree / 'src/new.rs').unlink(missing_ok=True)
                    (self.tree / 'src/type.rs').write_text('pub struct Value;\n')
                    (self.tree / 'src/caller.rs').write_text('pub fn value() -> u8 { 1 }\n')
                    (self.tree / 'rustfmt.toml').unlink(missing_ok=True)
                    self.machine.reset_mock()
                    def finalize(*args, **kwargs):
                        if change == 'created':
                            (self.tree / 'src/new.rs').write_text('pub struct New;\n')
                        elif change == 'changed':
                            (self.tree / 'src/type.rs').write_text('#[must_use] pub struct Value;\n')
                        elif change == 'format':
                            (self.tree / 'src/caller.rs').write_text('pub fn value() -> u8 {\n    1\n}\n')
                        else:
                            (self.tree / 'rustfmt.toml').write_text('max_width = 120\n')
                        return {'ok': True}
                    with patch.object(pipeline, 'finalize_style', side_effect=finalize), \
                         patch.object(pipeline, '_worker') as worker, \
                         patch.object(pipeline, '_round_workers') as rounds, \
                         patch.object(pipeline, 'run_codex') as agent:
                        self.assertTrue(self.settle()['ok'])
                    worker.assert_not_called()
                    rounds.assert_not_called()
                    agent.assert_not_called()
                    selected = self.machine.call_args.args[1]
                    expected = {'created': 'src/new.rs', 'changed': 'src/type.rs',
                                'format': 'src/caller.rs', 'config': 'src/type.rs'}[change]
                    self.assertIn(expected, selected)
                    self.assertIn(expected, self.session['repair_paths'])

    def test_resume_scans_clean_source_created_by_interrupted_alignment_without_agents(self):
        self.accepted_worker()
        def interrupted(*args, **kwargs):
            (self.tree / 'src/new.rs').write_text('pub struct New;\n')
            raise RuntimeError('interrupted alignment')
        with patch.object(pipeline, 'finalize_style', side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, 'interrupted alignment'):
                self.settle()
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True}), \
             patch.object(pipeline, '_worker') as worker, \
             patch.object(pipeline, '_round_workers') as rounds, \
             patch.object(pipeline, 'run_codex') as agent:
            self.assertTrue(self.settle()['ok'])
        worker.assert_not_called()
        rounds.assert_not_called()
        agent.assert_not_called()
        self.assertIn('src/new.rs', self.machine.call_args.args[1])

    def test_final_scan_blocker_prevents_alignment(self):
        self.machine.return_value['blocked'] = [{'path': 'src/type.rs', 'reason': 'parse failure'}]
        with patch.object(pipeline, 'finalize_style') as finalize:
            with self.assertRaisesRegex(RuntimeError, '未完成'):
                self.settle()
        finalize.assert_not_called()
        self.assertEqual(self.session['integration_analysis']['blocked'][0]['reason'], 'parse failure')

    def test_coverage_only_blocker_prevents_alignment(self):
        self.machine.return_value.update(exit_code=2, coverage=[{
            'path': 'src/type.rs', 'rule_id': 'IMPORT-001',
            'check_id': 'rustfmt-import-order', 'status': 'blocked',
            'evidence': 'Configured rustfmt unavailable'}])
        with patch.object(pipeline, 'finalize_style') as finalize:
            with self.assertRaisesRegex(RuntimeError, '未完成'):
                self.settle()
        finalize.assert_not_called()

    def test_each_settle_rechecks_machine_evidence_even_when_source_unchanged(self):
        with patch.object(pipeline, 'finalize_style', return_value={'ok': True}):
            self.assertTrue(self.settle()['ok'])
            count = self.machine.call_count
            self.assertTrue(self.settle()['ok'])
        self.assertGreater(self.machine.call_count, count)

    def test_unrelated_machine_diagnostic_does_not_expand_single_file_scope(self):
        self.session['workers'] = [{'tree': str(self.tree), 'done': ['src/caller.rs'],
                                   'pending': [], 'approved': [], 'inputs': {}}]
        self.machine.return_value['diagnostics'] = [
            {'path': 'src/type.rs', 'severity': 'error'}]
        with patch.object(pipeline, '_worker') as reviewer, \
             patch.object(pipeline, '_round_workers') as rounds, \
             patch.object(pipeline, 'run_codex') as agent:
            pipeline._integration_review(self.session, self.runtime, self.tree)
        reviewer.assert_not_called()
        rounds.assert_not_called()
        agent.assert_not_called()
        self.assertEqual(self.machine.call_args.args[1], ['src/caller.rs'])

    def test_semantic_deletion_after_alignment_requires_new_alignment(self):
        alignments = []
        calls = []
        def finalize(*args, **kwargs):
            alignments.append(True)
            return {'ok': True}
        def semantic(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                (self.tree / 'src/type.rs').unlink()
        with patch.object(pipeline, 'finalize_style', side_effect=finalize), \
             patch.object(pipeline, '_integration_review', side_effect=semantic):
            self.assertTrue(self.settle()['ok'])
        self.assertEqual(len(alignments), 2)

    def test_semantic_config_change_after_alignment_requires_new_alignment(self):
        alignments = []
        calls = []
        def finalize(*args, **kwargs):
            alignments.append(True)
            return {'ok': True}
        def semantic(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                (self.tree / 'rustfmt.toml').write_text('max_width = 120\n')
        with patch.object(pipeline, 'finalize_style', side_effect=finalize), \
             patch.object(pipeline, '_integration_review', side_effect=semantic):
            self.assertTrue(self.settle()['ok'])
        self.assertEqual(len(alignments), 2)

    def test_clean_context_changes_never_requeue_accepted_callers(self):
        for selection_mode in ('all', 'analyzer_errors'):
            for change in ('changed', 'deleted', 'config'):
                with self.subTest(selection_mode=selection_mode, change=change):
                    self.session = {'workers': [], 'selection_mode': selection_mode}
                    (self.tree / 'src/type.rs').write_text('pub struct Value;\n')
                    worker = self.accepted_worker()
                    inputs = worker['inputs']['src/caller.rs'].copy()
                    self.session['integration_review_worker'] = {
                        **worker, 'findings': {}, 'errors': {}}
                    if change == 'deleted':
                        (self.tree / 'src/type.rs').unlink()
                    elif change == 'changed':
                        (self.tree / 'src/type.rs').write_text('#[must_use] pub struct Value;\n')
                    else:
                        (self.tree / 'rustfmt.toml').write_text('max_width = 120\n')
                    self.assert_clean_review(changed={'src/type.rs'})
                    self.assert_clean_review()
                    self.assertEqual(worker['inputs']['src/caller.rs'], inputs)
                    self.assertEqual(worker['done'], ['src/caller.rs'])

    def round_patches(self, targets):
        def create(session, runtime, tree, selected, semantic, state, *, signature=None):
            targets.append((set(selected), dict(semantic)))
            state['rounds'] += 1
            state['seen'].append(signature)
            state['current'] = {'workers': [{'pending': sorted(selected)}],
                                'signature': signature}
            return state['current']
        def run(session, runtime, tree, state, **kwargs):
            current = state.pop('current')
            state['completed'].append(current)
        return (patch.object(pipeline, '_round_workers', side_effect=create),
                patch.object(pipeline, '_run_repair_round', side_effect=run))

    def test_actual_analyzer_errors_launch_only_error_targets_then_rescan(self):
        self.accepted_worker()
        targets = []
        clean = self.machine.return_value
        self.machine.side_effect = [{**clean, 'diagnostics': [
            {'path': 'src/caller.rs', 'severity': 'error'},
            {'path': 'src/type.rs', 'severity': 'warning'}]}, clean]
        create, run = self.round_patches(targets)
        with create, run:
            pipeline._integration_review(self.session, self.runtime, self.tree)
        self.assertEqual(targets, [({'src/caller.rs'}, {})])
        self.assertEqual(self.machine.call_count, 2)
        self.assertEqual(self.session['repair_coordinator']['rounds'], 1)
        self.assertEqual(self.session['integration_analysis']['diagnostics'], [])

    def test_active_unresolved_semantics_survive_clean_analyzer_until_repair(self):
        self.accepted_worker()
        finding = [{'rule_id': 'DOC-001', 'message': 'Missing public contract'}]
        self.session['integration_review_worker'] = {
            'tree': str(self.tree), 'done': [], 'pending': ['src/caller.rs'],
            'approved': [], 'findings': {'src/caller.rs': finding}, 'errors': {}}
        targets = []
        create, run = self.round_patches(targets)
        with create, run:
            pipeline._integration_review(self.session, self.runtime, self.tree)
        self.assertEqual(targets, [({'src/caller.rs'}, {'src/caller.rs': finding})])
        self.assertEqual(self.session['integration_review_worker']['findings'], {})
        self.assertEqual(self.machine.call_count, 2)

    def test_repeated_actual_error_stops_without_unbounded_agent_rounds(self):
        self.accepted_worker()
        self.machine.return_value['diagnostics'] = [
            {'path': 'src/caller.rs', 'severity': 'error'}]
        targets = []
        create, run = self.round_patches(targets)
        with create, run:
            with self.assertRaisesRegex(RuntimeError, '无进展'):
                pipeline._integration_review(self.session, self.runtime, self.tree)
        self.assertEqual(len(targets), 1)
        self.assertEqual(self.session['repair_coordinator']['rounds'], 1)

    def test_global_round_budget_stops_persisted_errors_before_another_round(self):
        self.accepted_worker()
        self.session['repair_coordinator'] = {
            'version': 1, 'rounds': 16, 'seen': [], 'completed': []}
        self.machine.return_value['diagnostics'] = [
            {'path': 'src/caller.rs', 'severity': 'error'}]
        with patch.object(pipeline, '_round_workers') as rounds:
            with self.assertRaisesRegex(RuntimeError, '16'):
                pipeline._integration_review(self.session, self.runtime, self.tree)
        rounds.assert_not_called()
        self.assertEqual(self.session['repair_coordinator']['rounds'], 16)

    def test_missing_active_semantic_source_blocks_without_discarding_finding(self):
        self.accepted_worker()
        finding = [{'rule_id': 'DOC-001', 'message': 'Missing public contract'}]
        self.session['integration_review_worker'] = {
            'tree': str(self.tree), 'done': [], 'pending': ['src/caller.rs'],
            'approved': [], 'findings': {'src/caller.rs': finding}, 'errors': {}}
        (self.tree / 'src/caller.rs').unlink()
        with patch.object(pipeline, '_round_workers') as rounds:
            with self.assertRaisesRegex(RuntimeError, '未解决语义任务'):
                pipeline._integration_review(self.session, self.runtime, self.tree)
        rounds.assert_not_called()
        self.assertEqual(self.session['integration_review_worker']['findings'],
                         {'src/caller.rs': finding})


if __name__ == '__main__':
    unittest.main()

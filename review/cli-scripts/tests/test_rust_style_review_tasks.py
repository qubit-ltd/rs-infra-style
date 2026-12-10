"""Task lifecycle regressions use real Git moves and saved worker states."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rust_style_review_tasks import reconcile_tasks
from rust_style_review_contract import project_context, revalidation_contract, migrate_execution_failures


class TaskLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tree = Path(self.temp.name)
        (self.tree / 'src').mkdir()
        (self.tree / 'src/lib.rs').write_text('pub fn value() {}\n')
        for args in [('init', '-q'), ('add', '.'), ('-c', 'user.name=Test', '-c',
                'user.email=test@example.com', 'commit', '-qm', 'baseline')]:
            subprocess.run(['git', '-C', str(self.tree), *args], check=True, capture_output=True)
        self.worker = {'tree': str(self.tree), 'pending': [], 'done': [],
                       'skipped': ['src/lib.rs'], 'errors': {}, 'findings': {}}
        self.session = {'task_attempts': {'src/lib.rs': 4}}

    def test_interrupted_modified_move_reschedules_actual_files_without_guessing_alias(self):
        from rust_style_review_state import capture_state
        old = 'src/lib.rs'
        self.worker['pending'] = [old]
        self.worker['skipped'] = []
        self.worker['errors'][old] = 'interrupted migration'
        logs = self.tree.parent / 'logs' / self.tree.name / 'v3'
        logs.mkdir(parents=True)
        self.addCleanup(__import__('shutil').rmtree, logs.parent)
        before = capture_state(self.tree)
        (logs / 'task-0001.before.json').write_text(json.dumps({
            'main_file': old, 'mode': 'fix', 'before': before}))
        (self.tree / old).unlink()
        (self.tree / 'src/new.rs').write_text('/// Newly documented.\npub fn value() {}\n')
        self.assertTrue(reconcile_tasks(self.session, self.worker))
        self.assertEqual(self.worker['pending'], ['src/new.rs'])
        self.assertEqual(self.worker['errors'], {})
        self.assertNotIn('path_aliases', self.worker)
        self.assertEqual(set(self.worker['approved']), {old, 'src/new.rs'})
        self.assertFalse(reconcile_tasks(self.session, self.worker))

    def test_accepted_modified_move_reschedules_only_recorded_edits(self):
        from rust_style_review_state import capture_state
        old = 'src/lib.rs'
        self.worker.update(pending=[old], skipped=[], errors={old: 'stale task'})
        logs = self.tree.parent / 'logs' / self.tree.name / 'v3'
        logs.mkdir(parents=True)
        self.addCleanup(__import__('shutil').rmtree, logs.parent)
        before = capture_state(self.tree)
        (logs / 'task-0001.before.json').write_text(json.dumps({
            'main_file': old, 'mode': 'fix', 'before': before}))
        (logs / 'task-0001.accepted.json').write_text(json.dumps({'changed_paths': [
            {'path': old}, {'path': 'src/new.rs'}]}))
        (self.tree / old).unlink()
        (self.tree / 'src/new.rs').write_text('/// Documented.\npub fn value() {}\n')
        (self.tree / 'src/unrelated.rs').write_text('pub fn unrelated() {}\n')
        self.assertTrue(reconcile_tasks(self.session, self.worker))
        self.assertEqual(self.worker['pending'], ['src/new.rs'])
        self.assertNotIn('src/unrelated.rs', self.worker['approved'])

    def test_previously_skipped_move_is_requeued_even_without_old_error(self):
        (self.tree / 'src/lib.rs').rename(self.tree / 'src/new.rs')
        self.assertTrue(reconcile_tasks(self.session, self.worker))
        self.assertEqual(self.worker['pending'], ['src/new.rs'])
        self.assertEqual(self.worker['skipped'], [])
        self.assertEqual(self.session['task_attempts'], {'src/new.rs': 4})
        before = json.dumps(self.worker, sort_keys=True)
        self.assertFalse(reconcile_tasks(self.session, self.worker))
        self.assertEqual(before, json.dumps(self.worker, sort_keys=True))

    def test_reappeared_skipped_source_reenters_pending(self):
        self.assertTrue(reconcile_tasks(self.session, self.worker))
        self.assertEqual(self.worker['pending'], ['src/lib.rs'])
        self.assertEqual(self.worker['skipped'], [])

    def test_true_deletion_archives_old_error_once(self):
        (self.tree / 'src/lib.rs').unlink()
        self.worker['errors']['src/lib.rs'] = 'interrupted old call'
        reconcile_tasks(self.session, self.worker)
        self.assertEqual(self.worker['errors'], {})
        self.assertEqual(self.worker['pending'], [])
        self.assertEqual(self.worker['task_history'][0]['previous_error'], 'interrupted old call')
        self.assertFalse(reconcile_tasks(self.session, self.worker))

    def test_ambiguous_skipped_move_preserves_original_checkpoint(self):
        (self.tree / 'src/lib.rs').rename(self.tree / 'src/a.rs')
        (self.tree / 'src/b.rs').write_bytes((self.tree / 'src/a.rs').read_bytes())
        self.worker['errors']['src/lib.rs'] = 'old failure'
        before = json.dumps(self.worker, sort_keys=True)
        with self.assertRaisesRegex(ValueError, '候选'):
            reconcile_tasks(self.session, self.worker)
        self.assertEqual(before, json.dumps(self.worker, sort_keys=True))

    def test_changed_read_allowlist_warrants_new_context_validation(self):
        source = self.tree / 'src/lib.rs'
        source.write_text('#[cfg(coverage)]\npub fn hook() {}\n')
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n')
        context = project_context(self.tree, 'src/lib.rs')
        result = self.tree / 'previous.json'
        result.write_text(json.dumps({'main_file': 'src/lib.rs', 'read_paths': [str(config.relative_to(self.tree))],
            'inputs': {'.infra/style/exceptions.toml': {'digest': context['identity']['.infra/style/exceptions.toml']}}}))
        self.worker['findings'] = {'src/lib.rs': [{'id': 'ATTR-003'}]}
        self.worker['last_results'] = {'src/lib.rs': str(result)}
        self.assertFalse(revalidation_contract(self.tree, 'src/lib.rs', self.worker, {})[1])
        config.write_text('format=1\n# policy reviewed\n')
        self.assertTrue(revalidation_contract(self.tree, 'src/lib.rs', self.worker, {})[1])

    def test_absent_policy_in_old_snapshot_warrants_revalidation_after_creation(self):
        (self.tree / 'src/lib.rs').write_text('#[cfg(coverage)]\npub fn hook() {}\n')
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n')
        result = self.tree / 'previous.json'
        result.write_text(json.dumps({'main_file': 'src/lib.rs',
            'read_paths': ['.infra/style/exceptions.toml'],
            'inputs': {'.infra/style/exceptions.toml': None}}))
        self.worker['findings'] = {'src/lib.rs': [{'id': 'ATTR-003'}]}
        self.worker['last_results'] = {'src/lib.rs': str(result)}
        self.assertTrue(revalidation_contract(self.tree, 'src/lib.rs', self.worker, {})[1])

    def test_nested_cargo_manifest_is_bound_to_worker_context(self):
        source = self.tree / 'tests/support/fixture/main.rs'
        source.parent.mkdir(parents=True)
        source.write_text('fn main() {}\n')
        manifest = source.parent / 'Cargo.toml'
        manifest.write_text('[package]\nname="fixture"\nversion="0.0.0"\n')
        context = project_context(self.tree, 'tests/support/fixture/main.rs')
        key = 'tests/support/fixture/Cargo.toml'
        self.assertIn(key, context['paths'])
        manifest.write_text(manifest.read_text() + '# new target evidence\n')
        self.assertNotEqual(context['identity'], project_context(self.tree, 'tests/support/fixture/main.rs')['identity'])

    def test_pending_deletion_is_retired_in_the_same_reconciliation(self):
        (self.tree / 'src/lib.rs').unlink()
        self.worker.update(pending=['src/lib.rs'], skipped=[], errors={'src/lib.rs': 'old failed call'})
        self.assertTrue(reconcile_tasks(self.session, self.worker))
        self.assertEqual(self.worker['pending'], [])
        self.assertEqual(self.worker['skipped'], ['src/lib.rs'])
        self.assertEqual(self.worker['errors'], {})
        self.assertEqual(self.worker['task_history'][0]['previous_error'], 'old failed call')

    def test_legacy_failure_cannot_refund_another_tasks_budget(self):
        log = self.tree / 'logs/worker-1/v3/task-0001.log'
        log.parent.mkdir(parents=True)
        log.write_text('ERROR: Invalid prompt: your prompt was flagged as potentially violating our usage policy.')
        log.with_suffix('.before.json').write_text(json.dumps({'main_file': 'src/other.rs'}))
        worker = {'tree': str(self.tree / 'worker-1'),
                  'errors': {'src/lib.rs': f'审查 agent 退出 1；现场与日志保留：{log}'}}
        self.assertFalse(migrate_execution_failures(self.session, worker))
        self.assertEqual(self.session['task_attempts']['src/lib.rs'], 4)

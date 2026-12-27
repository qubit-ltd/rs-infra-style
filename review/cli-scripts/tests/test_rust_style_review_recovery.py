"""Recover progress from immutable report evidence, using disposable trees only."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rust_style_review_engine import fingerprint
from rust_style_review_recovery import recover_reviews


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runtime = Path(self.temporary.name)
        self.tree = self.runtime / 'worker-1'
        self.main = 'src/lib.rs'
        self.context = 'src/context.rs'
        self.standard = '.codex/rust-style-rules/rust-coding-standard.md'
        for name, content in ((self.main, 'pub fn value() {}'),
                              (self.context, 'pub struct Context;'),
                              (self.standard, 'original rules')):
            target = self.tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self.logs = self.runtime / 'logs/worker-1/v3'
        self.logs.mkdir(parents=True)
        self.original = fingerprint(self.tree, [self.main, self.context, self.standard])
        self.report = {'main_file': self.main, 'inputs': self.original,
                       'rules_digest': 'original-digest', 'rules_source': {'version': 'old'},
                       'rules': [{'id': 'OLD-001', 'status': 'PASS'}],
                       'findings': [], 'unresolved': [], 'review_protocol': 4}
        self.accepted(self.report)
        self.worker = {'tree': str(self.tree), 'pending': [self.main], 'done': [],
                       'inputs': {self.main: json.loads(json.dumps(self.original))},
                       'findings': {}, 'errors': {}, 'requeued_by': {self.main: 'rules'}}
        self.session = {'workers': [self.worker]}
        (self.tree / self.standard).write_text('locked rules')

    def accepted(self, report, number=1):
        path = self.logs / f'task-{number:04d}.accepted.json'
        path.write_text(json.dumps(report))
        return path

    def test_rule_upgrade_restores_and_preserves_original_provenance(self):
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['workers'][0]['restored'], 1)
        self.assertEqual(self.worker['done'], [self.main])
        self.assertEqual(self.worker['pending'], [])
        self.assertEqual(self.worker['inputs'][self.main],
                         fingerprint(self.tree, self.original))
        provenance = self.worker['review_provenance'][self.main]
        self.assertEqual(provenance['rules_digest'], 'original-digest')
        self.assertEqual(provenance['rules_source'], {'version': 'old'})
        self.assertEqual(provenance['rule_ids'], ['OLD-001'])
        self.assertEqual(provenance['rules_inputs'][self.standard], self.original[self.standard])
        self.assertEqual(provenance['accepted_path'], str(self.logs / 'task-0001.accepted.json'))
        self.assertEqual(json.loads((self.logs / 'task-0001.accepted.json').read_text()), self.report)

    def test_real_source_and_context_changes_block_recovery(self):
        for name in (self.main, self.context):
            with self.subTest(name=name):
                target = self.tree / name
                original = target.read_text()
                target.write_text('changed')
                result = recover_reviews(self.session, self.runtime)
                self.assertEqual(result['workers'][0]['restored'], 0)
                self.assertEqual(self.worker['pending'], [self.main])
                target.write_text(original)

    def test_latest_accepted_failure_overrides_earlier_pass(self):
        self.accepted({**self.report, 'unresolved': [{'id': 'OLD-001'}]}, 2)
        self.assertEqual(recover_reviews(self.session, self.runtime)['workers'][0]['restored'], 0)

    def test_later_unaccepted_failure_blocks_recovery(self):
        (self.logs / 'task-0002.json').write_text(json.dumps({
            'main_file': self.main, 'rules': [{'id': 'OLD-001', 'status': 'FAIL'}]}))
        self.assertEqual(recover_reviews(self.session, self.runtime)['workers'][0]['restored'], 0)

    def test_more_rules_preserve_report_coverage_without_relabeling(self):
        self.report.update(rules_digest='new-digest', rules=[
            {'id': 'OLD-001', 'status': 'PASS'}, {'id': 'NEW-002', 'status': 'PASS'}])
        self.accepted(self.report)
        self.worker.update(pending=[], done=[self.main])
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['workers'][0]['retained'], 1)
        provenance = self.worker['review_provenance'][self.main]
        self.assertEqual(provenance['rules_digest'], 'new-digest')
        self.assertEqual(provenance['rule_ids'], ['NEW-002', 'OLD-001'])

    def test_recovery_is_idempotent(self):
        recover_reviews(self.session, self.runtime)
        snapshot = json.dumps(self.session, sort_keys=True)
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['workers'][0]['restored'], 0)
        self.assertEqual(result['workers'][0]['retained'], 1)
        self.assertEqual(json.dumps(self.session, sort_keys=True), snapshot)

    def test_session_input_cannot_hide_context_in_latest_report(self):
        del self.worker['inputs'][self.main][self.context]
        self.assertEqual(recover_reviews(self.session, self.runtime)['workers'][0]['restored'], 0)

    def test_current_findings_and_errors_block_recovery(self):
        for field in ('findings', 'errors'):
            with self.subTest(field=field):
                self.worker[field][self.main] = ['blocked']
                self.assertEqual(recover_reviews(self.session, self.runtime)['workers'][0]['restored'], 0)
                self.worker[field].clear()

    def test_pending_without_accepted_evidence_stays_pending(self):
        self.worker['pending'] = [self.context]
        self.worker['inputs'][self.context] = fingerprint(self.tree, [self.context])
        self.assertEqual(recover_reviews(self.session, self.runtime)['workers'][0]['restored'], 0)

    def test_missing_main_is_not_resurrected(self):
        self.worker['pending'] = []
        recover_reviews(self.session, self.runtime)
        self.assertEqual(self.worker['done'], [])

    def test_legacy_done_without_accepted_is_left_for_existing_validation(self):
        self.worker.update(pending=[], done=[self.context])
        self.worker['inputs'][self.context] = fingerprint(self.tree, [self.context])
        snapshot = json.dumps(self.session, sort_keys=True)
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['workers'][0]['unverified_retained'], 1)
        self.assertEqual(json.dumps(self.session, sort_keys=True), snapshot)

    def test_done_with_later_failure_is_demoted(self):
        self.worker.update(pending=[], done=[self.main])
        self.accepted({**self.report, 'findings': [{'id': 'OLD-001'}]}, 2)
        recover_reviews(self.session, self.runtime)
        self.assertEqual(self.worker['done'], [])
        self.assertEqual(self.worker['pending'], [self.main])

    def index_snapshot(self):
        relative = '.codex/rust-style-dependencies/index.json'
        index = self.tree / relative
        index.parent.mkdir(parents=True)
        index.write_text(json.dumps({'dependencies': [], 'locks': []}))
        old = fingerprint(self.tree, [relative])[relative]
        archive = index.parent / 'indexes' / (old['digest'] + '.json')
        archive.parent.mkdir()
        archive.write_bytes(index.read_bytes())
        self.original[relative] = old
        self.worker['inputs'][self.main][relative] = old
        self.accepted(self.report)
        return index, relative

    def test_compatible_index_metadata_is_normalized(self):
        index, relative = self.index_snapshot()
        index.write_text(json.dumps({'dependencies': [], 'locks': [],
                                     'standard_library': {'missing': 'unread'}}))
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 1)
        self.assertEqual(self.worker['inputs'][self.main][relative],
                         fingerprint(self.tree, [relative])[relative])

    def test_historical_policy_accepts_previously_normalized_compatible_index(self):
        index, relative = self.index_snapshot()
        index.write_text(json.dumps({'dependencies': [], 'locks': [],
                                     'standard_library': {'missing': 'unread'}}))
        # Earlier strict recovery already normalized the session, not the report.
        self.worker['inputs'][self.main][relative] = fingerprint(self.tree, [relative])[relative]
        first = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(first['restored'], 1)
        second = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(second['restored'], 0)
        self.assertEqual(second['retained'], 1)

    def test_changed_used_dependency_index_is_rejected(self):
        relative = '.codex/rust-style-dependencies/index.json'
        index = self.tree / relative
        index.parent.mkdir(parents=True)
        root = '.codex/rust-style-dependencies/dependency/old'
        source = self.tree / root / 'src/lib.rs'
        source.parent.mkdir(parents=True)
        source.write_text('pub struct Original;')
        record = {'package': 'dependency', 'version': '1', 'root': root, 'digest': 'old'}
        index.write_text(json.dumps({'dependencies': [record]}))
        old = fingerprint(self.tree, [relative])[relative]
        archive = index.parent / 'indexes' / (old['digest'] + '.json')
        archive.parent.mkdir()
        archive.write_bytes(index.read_bytes())
        self.original.update(fingerprint(self.tree, [relative, root + '/src/lib.rs']))
        self.worker['inputs'][self.main] = json.loads(json.dumps(self.original))
        self.accepted(self.report)
        index.write_text(json.dumps({'dependencies': [{**record, 'digest': 'new'}]}))
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected'], {'changed_inputs': 1})

    def test_historical_policy_rejects_incompatible_normalized_used_index(self):
        relative = '.codex/rust-style-dependencies/index.json'
        index = self.tree / relative
        index.parent.mkdir(parents=True)
        root = '.codex/rust-style-dependencies/dependency/old'
        record = {'package': 'dependency', 'version': '1', 'root': root, 'digest': 'old'}
        index.write_text(json.dumps({'dependencies': [record]}))
        old = fingerprint(self.tree, [relative])[relative]
        archive = index.parent / 'indexes' / (old['digest'] + '.json')
        archive.parent.mkdir()
        archive.write_bytes(index.read_bytes())
        self.report['inputs'][relative] = old
        source = root + '/src/lib.rs'
        self.report['inputs'][source] = self.original[self.main]
        self.worker['inputs'][self.main] = json.loads(json.dumps(self.report['inputs']))
        self.accepted(self.report)
        index.write_text(json.dumps({'dependencies': [{**record, 'digest': 'new'}]}))
        self.worker['inputs'][self.main][relative] = fingerprint(self.tree, [relative])[relative]
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected_paths'][self.main],
                         'session_report_input_mismatch')

    def test_stale_retry_guard_does_not_hide_unresolved_findings(self):
        self.worker['errors'][self.main] = f'风格修复无进展：{self.main}；仍有未解决项'
        self.worker['findings'][self.main] = [{'id': 'OLD-001'}]
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertIn(self.main, self.worker['errors'])
        self.assertEqual(self.worker['pending'], [self.main])

    def test_historical_recovery_preserves_explicit_absent_read_inputs(self):
        absent = 'src/old_location.rs'
        self.report['read_paths'] = [self.main, absent]
        self.report['inputs'][absent] = None
        self.worker['inputs'][self.main][absent] = None
        self.worker['errors'][self.main] = f'续审未收敛：{self.main}；调用上限'
        self.accepted(self.report)
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 1)
        self.assertNotIn(self.main, self.worker['errors'])
        self.assertIsNone(self.worker['inputs'][self.main][absent])

    def test_historical_recovery_rejects_unrecorded_read_input(self):
        self.report['read_paths'] = [self.main, 'src/unrecorded.rs']
        self.accepted(self.report)
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected'], {'incomplete_report_inputs': 1})

    def test_report_without_main_input_is_rejected(self):
        self.report['inputs'] = {self.context: self.original[self.context]}
        self.accepted(self.report)
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected'], {'incomplete_report_inputs': 1})

    def test_latest_pass_for_changed_snapshot_does_not_reuse_earlier_pass(self):
        self.report['inputs'] = {**self.original, self.context: {'digest': 'other', 'mode': 420}}
        self.accepted(self.report, 2)
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 0)

    def test_done_with_changed_context_is_requeued(self):
        self.worker.update(pending=[], done=[self.main])
        (self.tree / self.context).write_text('changed')
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['retained'], 0)
        self.assertEqual(self.worker['done'], [])
        self.assertEqual(self.worker['pending'], [self.main])

    def test_historical_policy_preserves_done_across_source_and_context_drift(self):
        self.worker.update(pending=[], done=[self.main])
        original_inputs = json.loads(json.dumps(self.worker['inputs']))
        for name in (self.main, self.context, self.standard):
            (self.tree / name).write_text('changed after accepted review')
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['retained'], 1)
        self.assertEqual(self.worker['done'], [self.main])
        self.assertEqual(self.worker['inputs'], original_inputs)
        self.assertEqual(json.loads((self.logs / 'task-0001.accepted.json').read_text()), self.report)

    def test_historical_policy_restores_context_only_pending_without_new_rule_claims(self):
        (self.tree / self.context).write_text('changed context')
        (self.tree / self.standard).write_text('| NEW-002 | Added rule |')
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 1)
        self.assertEqual(self.worker['inputs'][self.main], self.original)
        self.assertEqual(self.worker['review_provenance'][self.main]['rule_ids'], ['OLD-001'])

    def test_historical_policy_does_not_restore_failures_or_incomplete_evidence(self):
        for mutation, reason in (
                (lambda: self.worker['findings'].update({self.main: ['unresolved']}),
                 'current_findings_or_errors'),
                (lambda: self.report.update(unresolved=[{'id': 'OLD-001'}]),
                 'latest_accepted_failure'),
                (lambda: self.report.update(read_paths=[self.main, 'src/unread.rs']),
                 'incomplete_report_inputs'),
                (lambda: self.report['inputs'].update({self.context: {'digest': 'bad'}}),
                 'invalid_report_inputs')):
            with self.subTest(reason=reason):
                self.setUp()
                mutation()
                self.accepted(self.report)
                result = recover_reviews(self.session, self.runtime, recheck_context=False)
                self.assertEqual(result['restored'], 0)
                self.assertEqual(result['workers'][0]['rejected_paths'][self.main], reason)

    def test_historical_policy_rejects_session_report_mismatch(self):
        del self.worker['inputs'][self.main][self.context]
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected_paths'][self.main],
                         'session_report_input_mismatch')

    def test_historical_policy_recovers_clean_report_blocked_by_stale_retry_guard(self):
        self.worker['errors'][self.main] = (
            f'风格修复无进展：{self.main}；首次修正及 3 次重试为调用上限；'
            '仍有未解决项；规则与证据：；')
        self.session['task_attempts'] = {self.main: 4}
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 1)
        self.assertNotIn(self.main, self.worker['errors'])
        self.assertEqual(self.session['task_attempts'][self.main], 4)

    def test_historical_policy_retains_real_error_with_clean_report(self):
        self.worker['errors'][self.main] = '审查 agent 退出 1'
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertIn(self.main, self.worker['errors'])

    def test_historical_policy_recovers_git_modes_after_interrupted_resume(self):
        for git_mode, permissions in [('100644', 0o644), ('100644', 0o664),
                                      ('100755', 0o755), ('100755', 0o775)]:
            with self.subTest(git_mode=git_mode, permissions=oct(permissions)):
                self.setUp()
                self.report['inputs'][self.main]['mode'] = permissions
                self.worker['inputs'][self.main][self.main]['mode'] = permissions
                self.report['changes'] = {self.main: {
                    'change': 'MODIFIED',
                    'before': {'kind': 'file', 'mode': git_mode,
                               'digest': self.original[self.main]['digest']},
                    'after': {'kind': 'file', 'mode': git_mode,
                              'digest': self.original[self.main]['digest']}}}
                artifact = self.accepted(self.report)
                original_bytes = artifact.read_bytes()
                # A previous buggy resume demoted the accepted task to pending.
                saved = json.loads(json.dumps(self.session))
                first = recover_reviews(saved, self.runtime, recheck_context=False)
                self.assertEqual(first['restored'], 1)
                self.assertEqual(saved['workers'][0]['pending'], [])
                self.assertEqual(saved['workers'][0]['done'], [self.main])
                # Persist, interrupt, and reload: recovery must be idempotent.
                reloaded = json.loads(json.dumps(saved))
                second = recover_reviews(reloaded, self.runtime, recheck_context=False)
                self.assertEqual(second['restored'], 0)
                self.assertEqual(second['retained'], 1)
                self.assertEqual(reloaded, saved)
                self.assertEqual(artifact.read_bytes(), original_bytes)

    def test_historical_policy_rejects_wrong_or_unsupported_git_mode(self):
        for git_mode in ['100755', '120000', '100600', 'invalid']:
            with self.subTest(git_mode=git_mode):
                self.setUp()
                self.report['changes'] = {self.main: {
                    'before': {'kind': 'file', **self.original[self.main]},
                    'after': {'kind': 'file', 'mode': git_mode,
                              'digest': self.original[self.main]['digest']}}}
                self.accepted(self.report)
                result = recover_reviews(self.session, self.runtime, recheck_context=False)
                self.assertEqual(result['restored'], 0)
                self.assertEqual(result['workers'][0]['rejected_paths'][self.main],
                                 'invalid_report_changes')

    def test_historical_policy_rejects_tampered_recorded_source_change(self):
        self.report['changes'] = {self.main: {
            'before': {'kind': 'file', **self.original[self.main]},
            'after': {'kind': 'file', 'digest': '0' * 64, 'mode': 420},
            'change': 'modified'}}
        self.accepted(self.report)
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected_paths'][self.main],
                         'invalid_report_changes')

    def test_historical_policy_rejects_corrupt_archived_source(self):
        archive = self.logs / 'source-snapshots' / (self.original[self.main]['digest'] + '.bin')
        archive.parent.mkdir()
        archive.write_text('tampered historical source')
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected_paths'][self.main],
                         'invalid_source_snapshot')

    def test_historical_policy_demotes_done_without_accepted_evidence(self):
        self.worker.update(pending=[], done=[self.context])
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(self.worker['done'], [])
        self.assertEqual(self.worker['pending'], [self.context])
        self.assertEqual(result['workers'][0]['rejected_paths'][self.context],
                         'no_accepted_report')

    def test_historical_policy_does_not_hide_later_unfinished_attempt(self):
        (self.logs / 'task-0002.json').write_text(json.dumps({'main_file': self.main}))
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected_paths'][self.main],
                         'later_unaccepted_report')

    def test_historical_readonly_done_retains_recorded_findings_without_new_review(self):
        findings = [{'id': 'OLD-001', 'path': self.main, 'evidence': 'reported issue'}]
        self.session['mode'] = 'review'
        self.worker.update(pending=[], done=[self.main], findings={self.main: findings})
        self.report.update(mode='review', findings=findings, unresolved=findings,
                           rules=[{'id': 'OLD-001', 'status': 'FAIL'}])
        self.accepted(self.report)
        (self.tree / self.context).write_text('later context edit')
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['retained'], 1)
        self.assertEqual(self.worker['pending'], [])
        self.assertEqual(self.worker['findings'][self.main], findings)
        snapshot = json.dumps(self.session, sort_keys=True)
        recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(json.dumps(self.session, sort_keys=True), snapshot)

    def test_historical_readonly_pending_failure_is_not_promoted_to_done(self):
        self.session['mode'] = 'review'
        self.report.update(mode='review', unresolved=[{'id': 'OLD-001'}],
                           rules=[{'id': 'OLD-001', 'status': 'FAIL'}])
        self.accepted(self.report)
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(self.worker['pending'], [self.main])

    def legacy_evidence(self):
        (self.logs / 'task-0001.accepted.json').unlink()
        legacy = {key: value for key, value in self.report.items()
                  if key not in ('inputs', 'review_protocol', 'findings')}
        legacy['read_paths'] = [self.main, self.context]
        legacy['rules'][0]['evidence'] = 'checked original source'
        legacy['rules'].append({'id': 'VERIFY-001', 'status': 'FAIL',
                                'evidence': 'legacy dependency build failure'})
        legacy['unresolved'] = [{'id': 'VERIFY-001'}]
        artifact = self.logs.parent / 'session-0001.validated.json'
        artifact.write_text(json.dumps(legacy))
        self.worker.update(pending=[], done=[self.main])
        self.session.update(legacy=True, rules_digest='original-digest',
                            rules_source={'version': 'old'})
        return artifact, legacy

    def test_historical_policy_preserves_validated_legacy_done_with_original_provenance(self):
        artifact, _ = self.legacy_evidence()
        original_inputs = json.loads(json.dumps(self.worker['inputs']))
        (self.tree / self.main).write_text('later source edit')
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['retained'], 1)
        self.assertEqual(self.worker['done'], [self.main])
        self.assertEqual(self.worker['inputs'], original_inputs)
        provenance = self.worker['review_provenance'][self.main]
        self.assertEqual(provenance['accepted_path'], str(artifact))
        self.assertEqual(provenance['review_protocol'], 'legacy')
        self.assertEqual(provenance['rules_digest'], 'original-digest')

    def test_historical_policy_uses_original_legacy_provenance_after_session_rules_change(self):
        artifact, legacy = self.legacy_evidence()
        self.worker['review_provenance'] = {self.main: {
            'accepted_path': str(artifact), 'review_protocol': 'legacy',
            'rule_ids': sorted(rule['id'] for rule in legacy['rules']),
            'rules_digest': 'original-digest', 'rules_source': {'version': 'old'}}}
        self.session.update(rules_digest='new-session-rules', rules_source={'version': 'new'})
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['retained'], 1)
        self.assertEqual(self.worker['review_provenance'][self.main]['rules_digest'],
                         'original-digest')
        snapshot = json.dumps(self.session, sort_keys=True)
        recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(json.dumps(self.session, sort_keys=True), snapshot)

    def test_historical_policy_restores_legacy_context_only_pending_with_exact_provenance(self):
        artifact, legacy = self.legacy_evidence()
        self.worker['review_provenance'] = {self.main: {
            'accepted_path': str(artifact), 'review_protocol': 'legacy',
            'rule_ids': sorted(rule['id'] for rule in legacy['rules']),
            'rules_digest': 'original-digest', 'rules_source': {'version': 'old'}}}
        self.worker.update(pending=[self.main], done=[])
        (self.tree / self.context).write_text('later context change')
        original_inputs = json.loads(json.dumps(self.worker['inputs']))
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 1)
        self.assertEqual(self.worker['done'], [self.main])
        self.assertEqual(self.worker['pending'], [])
        self.assertEqual(self.worker['inputs'], original_inputs)

    def test_historical_policy_keeps_legacy_pending_without_provenance_unreviewed(self):
        self.legacy_evidence()
        self.worker.update(pending=[self.main], done=[])
        result = recover_reviews(self.session, self.runtime, recheck_context=False)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(self.worker['pending'], [self.main])

    def test_historical_policy_rejects_legacy_unproven_or_semantically_failed_done(self):
        artifact, legacy = self.legacy_evidence()
        for key, value in (('rules_digest', 'unproven'),
                           ('unresolved', [{'id': 'OLD-001'}])):
            with self.subTest(key=key):
                artifact.write_text(json.dumps({**legacy, key: value}))
                self.worker.update(pending=[], done=[self.main])
                result = recover_reviews(self.session, self.runtime, recheck_context=False)
                self.assertEqual(result['retained'], 0)
                self.assertEqual(self.worker['done'], [])
                self.assertEqual(self.worker['pending'], [self.main])

    def broken_report(self, main_file=None, accepted=False):
        suffix = '.accepted.json' if accepted else '.json'
        (self.logs / ('task-0002' + suffix)).write_text('{broken')
        if main_file is not None:
            (self.logs / 'task-0002.before.json').write_text(json.dumps({'main_file': main_file}))

    def test_unrelated_broken_report_does_not_block_recovery(self):
        self.broken_report(self.context)
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 1)
        self.assertEqual(result['workers'][0]['rejected'], {})

    def test_later_broken_report_for_same_path_blocks_recovery(self):
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                self.broken_report(self.main, accepted=accepted)
                result = recover_reviews(self.session, self.runtime)
                self.assertEqual(result['restored'], 0)
                self.assertEqual(result['workers'][0]['rejected'], {'invalid_later_report': 1})

    def test_unattributed_broken_report_is_audited_without_blocking_recovery(self):
        self.broken_report()
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 1)
        self.assertEqual(result['workers'][0]['unattributed_invalid_reports'], 1)

    def test_report_must_cover_all_installed_rule_ids(self):
        (self.tree / self.standard).write_text(
            '| ID | Rule |\n| --- | --- |\n| OLD-001 | Original |\n| NEW-002 | Added |\n')
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['workers'][0]['rejected'], {'missing_locked_rules': 1})
        self.report['rules'].append({'id': 'NEW-002', 'status': 'PASS'})
        self.accepted(self.report)
        result = recover_reviews(self.session, self.runtime)
        self.assertEqual(result['restored'], 1)
        self.assertEqual(self.worker['review_provenance'][self.main]['rule_ids'],
                         ['NEW-002', 'OLD-001'])

    def test_empty_duplicate_and_invalid_status_rules_are_rejected(self):
        for rules in ([], [{'id': 'OLD-001', 'status': 'PASS'}] * 2,
                      [{'id': 'OLD-001', 'status': 'UNKNOWN'}],
                      [{'status': 'PASS'}], ['OLD-001']):
            with self.subTest(rules=rules):
                self.accepted({**self.report, 'rules': rules})
                result = recover_reviews(self.session, self.runtime)
                self.assertEqual(result['restored'], 0)
                self.assertEqual(result['workers'][0]['rejected'], {'invalid_report_rules': 1})

    def test_fixed_and_not_applicable_are_valid_rule_results(self):
        self.report['rules'] = [{'id': 'OLD-001', 'status': 'FIXED'},
                                {'id': 'NEW-002', 'status': 'N/A'}]
        self.accepted(self.report)
        self.assertEqual(recover_reviews(self.session, self.runtime)['restored'], 1)


if __name__ == '__main__':
    unittest.main()

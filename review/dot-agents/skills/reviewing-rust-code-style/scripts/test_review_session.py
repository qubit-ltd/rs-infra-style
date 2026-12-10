#!/usr/bin/env python3
"""Black-box regression tests using disposable, real Git repositories."""
import concurrent.futures
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

CLI = Path(__file__).with_name('review-session.py')


class ReviewSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='review-session-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.repo = self.root / 'worktree'
        self.session = self.root / 'session'
        self.rules = self.root / 'rules.md'
        self.rules.write_text('| ID | Rule |\n| --- | --- |\n| R1 | First |\n| R2 | Second |\n')

    def git(self, *args, cwd=None):
        return subprocess.run(['git', *args], cwd=cwd or self.source,
                              check=True, capture_output=True, text=True).stdout.strip()

    def fixture(self, files=None):
        self.source.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'user.name', 'Disposable Test Fixture')
        for name, content in ({'a.rs': 'first\nsecond\nthird\n'} if files is None else files).items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git('add', '.')
        self.git('commit', '--allow-empty', '-qm', 'Disposable fixture baseline')
        self.git('worktree', 'add', '--detach', str(self.repo), 'HEAD')

    def cli(self, *args, code=0, session=True, human=False, force_random=False):
        command = [sys.executable, str(getattr(self, 'cli_path', CLI)), *map(str, args)]
        if force_random:
            command = [sys.executable, '-c',
                       "import os,runpy,secrets,sys; secrets.token_urlsafe=lambda n: '-forced-token'; "
                       "sys.argv=sys.argv[1:]; sys.path.insert(0,os.path.dirname(sys.argv[0])); runpy.run_path(sys.argv[0], run_name='__main__')",
                       *command[1:]]
        if session:
            command += ['--session', str(self.session)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, code, (command, result.stdout, result.stderr))
        if human:
            return result.stdout
        try:
            return json.loads(result.stdout)
        except ValueError:
            self.fail(f'CLI did not emit JSON: {result.stdout!r}; stderr={result.stderr!r}')

    def init(self, *extra, code=0):
        return self.cli('init', '--repo', self.repo, '--source', self.source,
                        '--rules', self.rules, *extra, code=code)

    def claim(self, worker='main', path=None):
        args = ['next', '--worker', worker]
        if path is not None:
            args += ['--path', path]
        return self.cli(*args)

    def read_all(self, worker='main', size=7):
        text = ''
        offset = 0
        while True:
            block = self.cli('read', '--worker', worker, '--max-chars', size)
            self.assertEqual(block['start'], offset)
            self.assertEqual(block['end'] - block['start'], len(block['text']))
            self.assertIn(block['token'], block['footer'])
            self.assertFalse(block['token'].startswith('-'), 'Token must be usable as a CLI argument')
            text += block['text']
            offset = block['end']
            self.cli('record', '--worker', worker, '--token', block['token'],
                     '--note', f'Inspected characters through {offset}')
            if offset == block['total_chars']:
                return text

    def file_rules(self, worker='main', status='PASS'):
        for rule in ('R1', 'R2'):
            self.cli('rule', '--worker', worker, '--id', rule, '--status', status,
                     '--evidence', 'L1: concrete fixture assessment')

    def finish(self, worker='main', status='PASS'):
        self.read_all(worker)
        self.file_rules(worker, status)
        self.cli('finish-file', '--worker', worker)

    def aggregate(self):
        for rule in ('R1', 'R2'):
            self.cli('repository-rule', '--id', rule, '--status', 'PASS',
                     '--evidence', 'All files inspected for cross-file consistency')
        for name in ('mechanical', 'semantic'):
            self.cli('validation', '--name', name, '--status', 'PASS',
                     '--evidence', 'Fixture check completed')

    def test_preflight_and_process_resume(self):
        self.fixture()
        preflight = self.cli('preflight', '--repo', self.source, session=False)
        self.assertFalse(preflight['dirty'])
        self.init()
        path = self.claim()['path']
        self.assertEqual(self.claim()['path'], path)
        self.assertEqual(self.read_all(), 'first\nsecond\nthird\n')
        self.file_rules()
        self.cli('finish-file', '--worker', 'main')
        self.aggregate()
        result = self.cli('verify')
        self.assertTrue(result['coverage_complete'])
        self.assertTrue(result['style_passed'])

    def test_next_can_claim_only_the_assigned_path(self):
        self.fixture({'a.rs': 'a', 'b.rs': 'b'})
        self.init()
        self.assertEqual(self.claim('worker-1', 'b.rs')['path'], 'b.rs')
        self.cli('read', '--worker', 'worker-2', code=2)
        self.assertEqual(self.claim('worker-2', 'a.rs')['path'], 'a.rs')
        self.assertEqual(self.claim('worker-1', 'b.rs')['path'], 'b.rs')
        self.cli('next', '--worker', 'worker-1', '--path', 'a.rs', code=2)
        self.cli('next', '--worker', 'worker-3', '--path', 'missing.rs', code=2)

    def test_dirty_fingerprint_content_and_explicit_authorization(self):
        self.fixture()
        (self.source / 'dirty').write_text('one')
        first = self.cli('preflight', '--repo', self.source, session=False)
        self.assertTrue(first['dirty'])
        self.init(code=2)
        (self.source / 'dirty').write_text('two')
        second = self.cli('preflight', '--repo', self.source, session=False)
        self.assertNotEqual(first['dirty_fingerprint'], second['dirty_fingerprint'])
        self.init('--dirty-approval', first['dirty_fingerprint'], code=2)
        self.init('--dirty-approval', second['dirty_fingerprint'])
        self.assertFalse((self.repo / 'dirty').exists())

    def test_init_worktree_and_session_guards(self):
        self.fixture()
        self.cli('init', '--repo', self.source, '--source', self.source,
                 '--rules', self.rules, code=2)
        outside = self.root / 'plain'
        outside.mkdir()
        self.cli('init', '--repo', outside, '--source', self.source,
                 '--rules', self.rules, code=2)
        self.cli('init', '--repo', self.repo, '--source', self.source,
                 '--session', self.repo / 'session', '--rules', self.rules,
                 session=False, code=2)
        (self.repo / 'dirty').write_text('unapproved worktree change')
        self.init(code=2)
        (self.repo / 'dirty').unlink()
        self.init()
        before = (self.session / 'state.json').read_bytes()
        self.init(code=2)
        self.assertEqual(before, (self.session / 'state.json').read_bytes())

    def test_threshold_twenty_and_twenty_one(self):
        self.fixture({f'{i:02}.rs': 'x' for i in range(20)})
        self.init()
        status = self.cli('status')
        self.assertEqual(status['execution_mode'], 'single')
        self.claim()
        self.cli('requeue', '--path', '00.rs', '--reason', 'Original worker stopped')
        (self.repo / 'extra.md').write_text('new')
        self.cli('sync')
        status = self.cli('status')
        self.assertEqual(status['total'], 20)
        self.assertEqual(status['execution_mode'], 'single')
        (self.repo / 'extra.rs').write_text('new')
        self.cli('sync')
        status = self.cli('status')
        self.assertEqual(status['total'], 21)
        self.assertEqual(status['execution_mode'], 'parallel')
        self.assertEqual(status['recommended_workers'], 2)
        self.cli('next', '--worker', 'main', code=2)
        self.cli('next', '--worker', 'coordinator', code=2)
        self.assertIsNotNone(self.claim('worker-1')['path'])

    def test_source_list_excludes_non_rust_generated_and_vendor_before_dispatch(self):
        self.fixture({'src/lib.rs': 'pub fn owned() {}\n',
                      'README.md': '# docs\n', 'Cargo.toml': '[package]\n',
                      '.github/workflows/ci.yml': 'name: CI\n',
                      'vendor/lib.rs': 'pub fn vendored() {}\n',
                      'src/generated/model.rs': 'pub struct Generated;\n'})
        status = self.init()
        self.assertEqual(status['total'], 1)
        listing = json.loads((self.session / 'rust-source-list.json').read_text())
        self.assertEqual(listing['included'], ['src/lib.rs'])
        self.assertEqual(set(listing['excluded']), {'vendor/lib.rs', 'src/generated/model.rs'})
        self.assertEqual(self.claim()['path'], 'src/lib.rs')

    def test_dispatch_requires_the_saved_rust_source_list(self):
        self.fixture({'a.rs': 'source'})
        self.init()
        (self.session / 'rust-source-list.json').write_text('{"included": ["other.rs"], "excluded": {}}')
        self.cli('next', '--worker', 'main', code=2)
        self.cli('sync')
        self.assertEqual(self.claim()['path'], 'a.rs')

    def test_hidden_untracked_ignore_binary_and_symlink_boundaries(self):
        self.fixture({'.hidden.rs': 'hidden', 'src/lib.rs': 'source', '.gitignore': 'ignored*\n'})
        self.init()
        (self.repo / '.new.rs').write_text('untracked')
        (self.repo / 'ignored.rs').write_text('ignored')
        (self.repo / 'binary.rs').write_bytes(b'\x00\xff')
        os.symlink(self.rules, self.repo / 'outside.rs')
        self.cli('sync')
        self.assertEqual(self.cli('status')['total'], 5)
        seen = set()
        for _ in range(5):
            item = self.claim()
            if item.get('path') is None:
                break
            path = item['path']
            seen.add(path)
            if path == 'binary.rs':
                self.cli('block', '--worker', 'main', '--reason', 'Undecodable Rust source')
            elif path == 'outside.rs':
                self.cli('exclude', '--worker', 'main', '--reason', 'External symlink boundary')
            else:
                self.finish()
        self.assertTrue({'.hidden.rs', '.new.rs', 'src/lib.rs'} <= seen)
        self.assertNotIn('ignored.rs', seen)
        self.cli('verify', code=1)
        self.assertGreater(self.cli('status')['blocked'], 0)

    def test_read_requires_contiguous_ack_and_fresh_footer_token(self):
        self.fixture({'a.rs': 'a' * 150 + '\nlast'})
        self.init()
        self.claim()
        first = self.cli('read', '--worker', 'main', '--max-chars', 40)
        repeat = self.cli('read', '--worker', 'main', '--max-chars', 40)
        self.assertEqual(first, repeat)
        smaller = self.cli('read', '--worker', 'main', '--max-chars', 13)
        self.assertEqual(smaller['start'], 0)
        self.assertEqual(smaller['end'], 13)
        self.cli('record', '--worker', 'main', '--token', first['token'], '--note', 'old', code=2)
        self.cli('record', '--worker', 'main', '--token', smaller['token'], '--note', '', code=2)
        self.cli('record', '--worker', 'main', '--note', 'missing token', code=2)
        self.cli('rule', '--worker', 'main', '--id', 'R1', '--status', 'PASS', '--evidence', 'premature', code=2)
        self.cli('finish-file', '--worker', 'main', code=2)
        self.assertEqual(self.read_all(size=13), 'a' * 150 + '\nlast')
        self.cli('record', '--worker', 'main', '--token', smaller['token'], '--note', 'replay', code=2)

    def test_empty_file_requires_one_confirmed_block(self):
        self.fixture({'empty.rs': ''})
        self.init()
        self.claim()
        self.cli('rule', '--worker', 'main', '--id', 'R1', '--status', 'N/A', '--evidence', 'empty', code=2)
        self.assertEqual(self.read_all(), '')
        self.file_rules(status='N/A')
        self.cli('finish-file', '--worker', 'main')
        self.assertEqual(self.cli('status')['completed'], 1)

    def test_rule_omission_unknown_empty_and_review_fixed_rejected(self):
        self.fixture()
        self.init()
        self.claim()
        self.read_all()
        for rule, status, evidence in [('unknown', 'PASS', 'reason'), ('R1', 'PASS', ''), ('R1', 'FIXED', 'reason')]:
            self.cli('rule', '--worker', 'main', '--id', rule, '--status', status,
                     '--evidence', evidence, code=2)
        self.cli('rule', '--worker', 'main', '--id', 'R1', '--status', 'PASS', '--evidence', 'L1 reviewed')
        self.cli('finish-file', '--worker', 'main', code=2)
        self.cli('rule', '--worker', 'main', '--id', 'R2', '--status', 'N/A', '--evidence', 'No matching construct')
        self.cli('finish-file', '--worker', 'main')

    def test_fail_is_coverage_complete_but_require_passing_fails(self):
        self.fixture()
        self.init()
        self.claim()
        self.finish(status='FAIL')
        self.aggregate()
        result = self.cli('verify')
        self.assertTrue(result['coverage_complete'])
        self.assertFalse(result['style_passed'])
        self.cli('verify', '--require-passing', code=1)

    def test_fix_owner_can_refresh_only_owned_file_after_immediate_repair(self):
        self.fixture()
        self.init('--mode', 'fix')
        self.claim()
        self.read_all()
        self.cli('rule', '--worker', 'main', '--id', 'R1', '--status', 'FAIL',
                 '--evidence', 'a.rs:1 has the style violation')
        self.cli('rule', '--worker', 'main', '--id', 'R2', '--status', 'PASS',
                 '--evidence', 'a.rs reviewed')
        (self.repo / 'a.rs').write_text('fixed\n')
        result = self.cli('refresh-file', '--worker', 'main', '--evidence',
                          'Applied the minimal correction and ran the focused regression')
        self.assertEqual(result['state'], 'active')
        self.assertEqual(result['action'], 'read')
        self.assertIn('没有当前文件', self.cli('read', '--worker', 'another', code=2)['error'])
        self.assertEqual(self.read_all(), 'fixed\n')
        self.cli('rule', '--worker', 'main', '--id', 'R1', '--status', 'FIXED',
                 '--evidence', 'Original violation corrected; focused regression passed; reread a.rs')
        self.cli('rule', '--worker', 'main', '--id', 'R2', '--status', 'PASS',
                 '--evidence', 'a.rs reread after repair')
        self.cli('finish-file', '--worker', 'main')
        events = json.loads((self.session / 'state.json').read_text())['events']
        refresh = next(event for event in events if event['action'] == 'refresh-file')
        self.assertEqual(refresh['previous_rules']['R1']['status'], 'FAIL')

    def test_repository_rules_and_validation_are_required(self):
        self.fixture()
        self.init()
        self.cli('repository-rule', '--id', 'R1', '--status', 'PASS', '--evidence', 'premature', code=2)
        self.claim()
        self.finish()
        self.cli('verify', code=1)
        for rule in ('R1', 'R2'):
            self.cli('repository-rule', '--id', rule, '--status', 'PASS', '--evidence', 'aggregated')
        self.cli('verify', code=1)
        self.cli('validation', '--name', 'mechanical', '--status', 'N/A', '--evidence', 'skip', code=2)
        self.cli('validation', '--name', 'alignment', '--status', 'PASS', '--evidence', 'forbidden review run', code=2)
        self.cli('validation', '--name', 'mechanical', '--status', 'FAIL', '--evidence', 'Found mechanical issue')
        self.cli('verify', code=1)
        self.cli('validation', '--name', 'semantic', '--status', 'PASS', '--evidence', 'Reviewed semantics')
        result = self.cli('verify')
        self.assertTrue(result['coverage_complete'])
        self.assertFalse(result['style_passed'])

    def test_fix_mode_requires_full_validation_set(self):
        self.fixture()
        self.init('--mode', 'fix')
        self.claim()
        self.finish(status='FIXED')
        self.aggregate()
        self.cli('verify', code=1)
        for name in ('alignment', 'diff'):
            self.cli('validation', '--name', name, '--status', 'N/A', '--evidence', 'Not applicable to fixture')
        self.cli('validation', '--name', 'compile', '--status', 'N/A', '--evidence', 'Cannot skip compilation', code=2)
        self.cli('validation', '--name', 'compile', '--status', 'PASS', '--evidence', 'Fixture compilation verified')
        self.assertTrue(self.cli('verify')['coverage_complete'])

    def test_hash_changes_addition_deletion_and_rules_sync_invalidate(self):
        self.fixture()
        self.init()
        self.claim()
        self.finish()
        self.aggregate()
        (self.repo / 'a.rs').write_text('changed')
        self.cli('verify', code=1)
        self.cli('sync')
        self.assertEqual(self.cli('status')['completed'], 0)
        self.claim()
        self.finish()
        self.cli('verify', code=1)
        self.aggregate()
        (self.repo / 'new.rs').write_text('new')
        (self.repo / 'a.rs').unlink()
        self.cli('verify', code=1)
        self.cli('sync')
        self.assertEqual(self.cli('status')['total'], 1)
        self.assertEqual(self.claim()['path'], 'new.rs')
        self.finish()
        self.aggregate()
        self.rules.write_text(self.rules.read_text().replace('First', 'First changed'))
        self.cli('verify', code=1)
        self.cli('sync')
        self.assertEqual(self.cli('status')['completed'], 0)

    def test_active_sync_and_changed_file_finish_rejected(self):
        self.fixture()
        self.init()
        self.claim()
        self.read_all()
        self.file_rules()
        self.cli('sync', code=2)
        (self.repo / 'a.rs').write_text('changed')
        self.cli('finish-file', '--worker', 'main', code=2)
        self.cli('requeue', '--path', 'a.rs', '--reason', 'Worker stopped before synchronization')
        self.cli('sync')
        self.assertEqual(self.cli('status')['completed'], 0)

    def test_owner_concurrent_claims_and_explicit_takeover(self):
        self.fixture({'a.rs': 'a', 'b.rs': 'b'})
        self.init()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            items = list(pool.map(lambda i: self.claim(f'w{i}'), range(8)))
        claimed = [item['path'] for item in items if item.get('path')]
        self.assertEqual(len(claimed), 2)
        self.assertEqual(len(set(claimed)), 2)
        active = self.cli('status')['active']
        owner = active[0]['worker']
        path = active[0]['path']
        token = self.cli('read', '--worker', owner)['token']
        self.cli('read', '--worker', 'stranger', code=2)
        self.cli('requeue', '--path', path, '--reason', 'Coordinator stopped previous worker')
        self.assertEqual(self.claim('replacement')['path'], path)
        self.cli('record', '--worker', owner, '--token', token, '--note', 'stale owner', code=2)
        self.finish('replacement')

    def test_status_human_heartbeat_and_reports(self):
        self.fixture()
        self.init()
        status = self.cli('status')
        self.assertEqual((status['completed'], status['total'], status['percent']), (0, 1, 0.0))
        output = self.cli('status', '--human', human=True)
        self.assertIn('已完成：0 / 1 个文件，进度 0.0%', output)
        self.assertIn('当前文件：', output)
        self.assertTrue(self.cli('heartbeat')['due'])
        self.cli('heartbeat', '--record')
        self.assertFalse(self.cli('heartbeat')['due'])
        self.claim()
        self.cli('report')
        for name in ('checklist.md', 'resume.md'):
            self.assertTrue((self.session / name).is_file())
        self.assertIn(str(self.session), (self.session / 'resume.md').read_text())

    def test_concurrent_writes_keep_state_valid_and_corruption_fails_closed(self):
        self.fixture()
        self.init()
        stop = threading.Event()
        observed_errors = []

        def observe_atomic_state():
            while not stop.is_set():
                try:
                    json.loads((self.session / 'state.json').read_text())
                except (OSError, ValueError) as error:
                    observed_errors.append(str(error))
                    return

        observer = threading.Thread(target=observe_atomic_state)
        observer.start()
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(lambda _: self.cli('heartbeat', '--record'), range(12)))
        finally:
            stop.set()
            observer.join()
        self.assertEqual(observed_errors, [])
        self.assertIsInstance(json.loads((self.session / 'state.json').read_text()), dict)
        self.assertEqual(self.cli('status')['completed'], 0)
        (self.session / 'state.json').write_text('{invalid')
        self.cli('status', code=2)
        self.cli('verify', code=2)
        self.init(code=2)

    def test_missing_state_and_invalid_rules_fail_closed(self):
        self.fixture()
        self.cli('status', code=2)
        self.rules.write_text('no indexed rules')
        self.init(code=2)
        self.rules.write_text('| ID | Rule |\n| --- | --- |\n| R1 | first |\n| R1 | conflicting |\n')
        self.init(code=2)

    def test_empty_scope_is_not_success(self):
        self.fixture({})
        self.init()
        status = self.cli('status')
        self.assertEqual((status['completed'], status['total'], status['percent']), (0, 0, 0.0))
        self.assertIsNone(self.claim()['path'])
        self.cli('verify', code=1)

    def test_unicode_and_newline_paths_use_character_offsets(self):
        name = 'odd\n名字.rs'
        contents = '你好🌟\n第二行'
        self.fixture({name: contents})
        self.init()
        self.assertEqual(self.claim()['path'], name)
        self.assertEqual(self.read_all(size=2), contents)
        self.file_rules()
        self.cli('finish-file', '--worker', 'main')
        self.aggregate()
        self.assertTrue(self.cli('verify')['coverage_complete'])

    def test_symlink_session_and_symlink_state_rejected(self):
        self.fixture()
        real = self.root / 'real-session'
        real.mkdir()
        os.symlink(real, self.session)
        self.init(code=2)
        self.session.unlink()
        self.init()
        state = self.session / 'state.json'
        target = self.root / 'copied-state.json'
        target.write_bytes(state.read_bytes())
        state.unlink()
        os.symlink(target, state)
        self.cli('status', code=2)

    def test_blocked_file_requeue_resumes_confirmed_progress(self):
        self.fixture()
        self.init()
        self.claim()
        first = self.cli('read', '--worker', 'main', '--max-chars', 5)
        self.cli('record', '--worker', 'main', '--token', first['token'], '--note', 'First five characters inspected')
        self.cli('block', '--worker', 'main', '--reason', 'Permission problem requires repair')
        self.assertEqual(self.cli('status')['blocked'], 1)
        self.cli('verify', code=1)
        self.cli('requeue', '--path', 'a.rs', '--reason', 'Permission problem repaired; previous worker stopped')
        self.claim('replacement')
        block = self.cli('read', '--worker', 'replacement')
        self.assertEqual(block['start'], first['end'])
        self.cli('record', '--worker', 'replacement', '--token', block['token'], '--note', 'Remaining lines inspected')
        self.file_rules('replacement')
        self.cli('finish-file', '--worker', 'replacement')
        self.aggregate()
        self.assertTrue(self.cli('verify')['coverage_complete'])

    def test_explicit_boundary_exclusions_are_separate_from_checked_text(self):
        self.fixture({'a.rs': 'text'})
        self.init()
        self.claim()
        self.cli('exclude', '--worker', 'main', '--reason', 'Want to skip ordinary text', code=2)
        self.finish()
        os.symlink(self.rules, self.repo / 'external-a.rs')
        os.symlink(self.rules, self.repo / 'external-b.rs')
        self.cli('sync')
        for _ in range(2):
            self.claim()
            self.cli('exclude', '--worker', 'main', '--reason', 'External symlink outside Rust source boundary')
        status = self.cli('status')
        self.assertEqual((status['completed'], status['checked'], status['excluded'], status['total']), (3, 1, 2, 3))
        self.aggregate()
        self.assertTrue(self.cli('verify')['coverage_complete'])
        self.cli('report')
        self.assertIn('EXCLUDED', (self.session / 'checklist.md').read_text())

    def test_all_excluded_scope_cannot_verify(self):
        self.fixture({'initial.rs': 'baseline'})
        self.init()
        (self.repo / 'initial.rs').unlink()
        os.symlink(self.rules, self.repo / 'external.rs')
        self.cli('sync')
        self.claim()
        self.cli('exclude', '--worker', 'main', '--reason', 'External symlink boundary')
        self.aggregate()
        self.cli('verify', code=1)

    def test_independent_clone_and_head_mismatch_rejected(self):
        self.fixture()
        clone = self.root / 'clone'
        self.git('clone', '-q', str(self.source), str(clone))
        self.cli('init', '--repo', clone, '--source', self.source, '--rules', self.rules, code=2)
        (self.source / 'new').write_text('next baseline')
        self.git('add', 'new')
        self.git('commit', '-qm', 'Second disposable baseline')
        self.init(code=2)

    def test_staged_and_unstaged_contents_affect_dirty_fingerprint(self):
        self.fixture()
        path = self.source / 'a.rs'
        path.write_text('staged')
        self.git('add', 'a.rs')
        staged = self.cli('preflight', '--repo', self.source, session=False)
        self.assertTrue(staged['dirty'])
        self.assertTrue(staged['changes'])
        path.write_text('unstaged on top')
        both = self.cli('preflight', '--repo', self.source, session=False)
        self.assertNotEqual(staged['dirty_fingerprint'], both['dirty_fingerprint'])
        self.init('--dirty-approval', staged['dirty_fingerprint'], code=2)
        self.init('--dirty-approval', both['dirty_fingerprint'])

    def test_submodule_and_git_metadata_are_outside_rust_scope(self):
        self.fixture()
        nested = self.root / 'submodule-origin'
        nested.mkdir()
        self.git('init', '-q', cwd=nested)
        self.git('config', 'user.email', 'fixture@example.invalid', cwd=nested)
        self.git('config', 'user.name', 'Disposable Fixture', cwd=nested)
        (nested / 'inner.rs').write_text('inner')
        self.git('add', '.', cwd=nested)
        self.git('commit', '-qm', 'Disposable submodule baseline', cwd=nested)
        self.git('-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(nested), 'dep')
        self.git('commit', '-qam', 'Disposable submodule registration')
        self.git('checkout', '--detach', 'HEAD', cwd=self.repo)
        self.git('reset', '--hard', self.git('rev-parse', 'HEAD'), cwd=self.repo)
        self.init()
        self.assertEqual(self.cli('status')['total'], 1)
        self.assertEqual(self.claim()['path'], 'a.rs')
        self.finish()
        self.assertEqual(self.cli('status')['excluded'], 0)

    def test_hardlinked_state_fails_closed(self):
        self.fixture()
        self.init()
        os.link(self.session / 'state.json', self.root / 'state-hardlink')
        self.cli('status', code=2)
        self.cli('heartbeat', '--record', code=2)

    def test_resume_commands_follow_read_rule_and_finish_stages(self):
        self.fixture({'a.rs': 'first', 'b.rs': 'second'})
        self.init()
        self.cli('report')
        self.assertIn('--path a.rs', (self.session / 'resume.md').read_text())
        self.claim()
        self.cli('report')
        self.assertNotIn(' next --session ', (self.session / 'resume.md').read_text())
        self.assertIn(' read ', (self.session / 'resume.md').read_text())
        self.read_all()
        self.cli('report')
        resume = (self.session / 'resume.md').read_text()
        self.assertIn(' rule ', resume)
        self.assertIn('--id R1', resume)
        self.assertIn('--id R2', resume)
        self.file_rules()
        self.cli('report')
        self.assertIn(' finish-file ', (self.session / 'resume.md').read_text())

    def test_parallel_resume_does_not_assign_global_queue_head_to_worker(self):
        self.fixture({f'{index:02}.rs': 'source' for index in range(21)})
        self.init()
        self.cli('report')
        resume = (self.session / 'resume.md').read_text()
        self.assertIn('待领取：', resume)
        self.assertNotIn(' next --session ', resume)
        self.assertIn('派单路径', resume)

    def default_authority_fixture(self):
        docs = self.root / 'downloaded-main' / 'style-standard'
        docs.mkdir(parents=True)
        (docs / 'rust-coding-standard.md').write_text(self.rules.read_text())
        for name in ('README.md', 'rust-file-header.md', 'readme-structure.md', 'development-validation.md'):
            (docs / name).write_text('Authoritative fixture: ' + name)
        (docs.parent / 'manifest.json').write_text(json.dumps({
            'repository': 'https://github.com/qubit-ltd/rs-infra-style.git',
            'branch': 'main', 'commit': 'fixture-main-1', 'source': 'doc/style-standard'}))
        wrapper = self.root / 'default-driver.py'
        wrapper.write_text(
            'import sys\nfrom pathlib import Path\n'
            + f'sys.path.insert(0, {str(CLI.parent)!r})\n'
            + 'import rust_style_standard as standard\n'
            + f'docs = Path({str(docs)!r})\n'
            + 'def checked(**kwargs):\n'
            + '    if (docs.parent / "offline").exists(): raise RuntimeError("remote unavailable")\n'
            + '    return docs\n'
            + 'standard.ensure_current = checked\n'
            + 'from review_session.cli import main\nraise SystemExit(main())\n')
        self.cli_path = wrapper
        return docs

    def test_all_default_authority_sources_invalidate_saved_review(self):
        self.fixture()
        docs = self.default_authority_fixture()
        for authority in ('rust-file-header.md', 'readme-structure.md', 'development-validation.md'):
            with self.subTest(authority=authority):
                self.session = self.root / ('session-' + authority)
                self.cli('init', '--repo', self.repo, '--source', self.source)
                self.claim()
                self.finish()
                self.aggregate()
                self.cli('verify', '--require-passing')
                target = docs / authority
                target.write_text(target.read_text() + '\nChanged authoritative requirement.\n')
                self.cli('verify', '--require-passing', code=1)
                self.cli('sync')
                self.assertEqual(self.cli('status')['completed'], 0)

    def test_default_resume_does_not_fall_back_when_remote_unavailable(self):
        self.fixture()
        docs = self.default_authority_fixture()
        self.cli('init', '--repo', self.repo, '--source', self.source)
        (docs.parent / 'offline').touch()
        result = self.cli('verify', code=2)
        self.assertIn('remote unavailable', result['error'])

    def test_token_with_dash_random_input_roundtrips_real_cli(self):
        self.fixture()
        self.init()
        self.claim()
        block = self.cli('read', '--worker', 'main', force_random=True)
        self.assertFalse(block['token'].startswith('-'))
        self.assertIn('-forced-token', block['token'])
        self.cli('record', '--worker', 'main', '--token', block['token'],
                 '--note', 'Read full block with controlled random token input')
        self.file_rules()
        self.cli('finish-file', '--worker', 'main')
        self.aggregate()
        self.assertTrue(self.cli('verify')['coverage_complete'])

    def test_next_actions_follow_preserved_read_and_rule_progress(self):
        self.fixture()
        self.init()
        self.claim()
        self.read_all()
        with self.subTest(stage='confirmed EOF'):
            self.assertEqual(self.claim()['action'], 'rule')
        self.cli('requeue', '--path', 'a.rs', '--reason', 'Original worker stopped after full read')
        with self.subTest(stage='replacement preserves EOF'):
            self.assertEqual(self.claim('replacement')['action'], 'rule')
        self.file_rules('replacement')
        with self.subTest(stage='all rules recorded'):
            self.assertEqual(self.claim('replacement')['action'], 'finish-file')


if __name__ == '__main__':
    unittest.main()

import importlib.util
from collections import deque
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import json

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import rust_style_review_state as review_state
spec = importlib.util.spec_from_file_location('rust_style_review', SCRIPTS / 'rust_style_review.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode())
    return result.stdout


class TokenUsageTests(unittest.TestCase):
    def test_runtime_sums_all_codex_sessions_across_resumes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for relative, usage in [
                    ('worker-1/session-0001.log', 100),
                    ('worker-1/session-0002.log', 200),
                    ('worker-2/session-0001.log', 300),
                    ('worker-2/align-ci/repair-01.log', 900),
                    ('project-validation/repair-01.log', 100),
                    ('shared-path-resolution/session.log', 800),
                    ('worker-2/cargo-check.log', 700)]:
                log = root / 'logs' / relative
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text(f'model: model-a\nuser\ntokens used\n{usage}\n')
            output = io.StringIO()
            with patch.object(runner, 'CODEX_CALLS', []), redirect_stdout(output):
                runner.report_token_usage(root)
            self.assertIn('token 总量：2,400', output.getvalue())

    def test_current_run_groups_models_and_marks_missing_usage(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            records = []
            for index, (model, count) in enumerate([
                    ('model-a', '1,200'), ('model-a', '300'), ('model-b', '50'),
                    ('model-b', None)]):
                log = root / f'{index}.log'
                log.write_text(f'OpenAI Codex\n--------\nmodel: {model}\n--------\nuser\n'
                               + (f'tokens used\n{count}\n' if count else 'ERROR\n'))
                records.append((log, None))
            # An old resume log must not enter this invocation's totals.
            (root / 'old.log').write_text('model: old\ntokens used\n999999\n')
            output = io.StringIO()
            with patch.object(runner, 'CODEX_CALLS', records), redirect_stdout(output):
                runner.report_token_usage()
            summary = output.getvalue()
            self.assertIn('model-a：1,500', summary)
            self.assertIn('model-b：50', summary)
            self.assertIn('token 总量：1,550', summary)
            self.assertIn('1 次调用未返回 token 用量', summary)
            self.assertNotIn('old', summary)

    def test_runtime_counts_current_head_resolution_and_validation_sessions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for path, tokens in [
                    ('logs/current-head-1/resolution.log', 100),
                    ('current-head-1-validation/logs/project-validation/repair-01.log', 200)]:
                log = root / path
                log.parent.mkdir(parents=True)
                log.write_text(f'model: model-a\nuser\ntokens used\n{tokens}\n')
            output = io.StringIO()
            with redirect_stdout(output):
                runner.report_token_usage(root)
            self.assertIn('token 总量：300', output.getvalue())

    def test_failed_or_interrupted_calls_are_registered(self):
        with tempfile.TemporaryDirectory() as temporary:
            for error in (OSError('cannot start'), KeyboardInterrupt()):
                records = []
                log = Path(temporary) / 'session.log'
                with patch.object(runner, 'CODEX_CALLS', records), \
                        patch.object(runner.subprocess, 'run', side_effect=error):
                    with self.assertRaises(type(error)):
                        runner.run_codex(['codex', 'exec', '--model', 'chosen'],
                                         log, 'prompt', None)
                self.assertEqual(records, [(log, 'chosen')])

    def test_exit_prints_statistics_and_preserves_failure_code(self):
        result = subprocess.run(['bash', str(SCRIPTS / 'rust-style-review.sh'),
                                 '/does-not-exist/rust-review'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('模型：未调用', result.stdout)
        self.assertIn('token 总量：0', result.stdout)

    def test_successful_exit_also_prints_statistics(self):
        result = subprocess.run(['bash', str(SCRIPTS / 'rust-style-review.sh'), '--help'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn('模型：未调用', result.stdout)
        self.assertIn('token 总量：0', result.stdout)

    def test_nonzero_codex_exit_keeps_reported_usage(self):
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / 'failed.log'
            command = [sys.executable, '-c',
                       'print("model: actual-model\\ntokens used\\n123"); exit(7)']
            output = io.StringIO()
            with patch.object(runner, 'CODEX_CALLS', []), redirect_stdout(output):
                outcome = runner.run_codex(command, log, '', None)
                runner.report_token_usage()
            self.assertEqual(outcome.returncode, 7)
            self.assertIn('actual-model：123', output.getvalue())
            self.assertIn('token 总量：123', output.getvalue())


class ScriptUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.email', 'unit@example.com')
        git(self.repo, 'config', 'user.name', 'Unit Test')
        (self.repo / 'src/sub').mkdir(parents=True)
        (self.repo / 'src/a.rs').write_text('pub fn a() {}\n')
        (self.repo / 'src/sub/b.rs').write_text('pub fn b() {}\n')
        (self.repo / 'other.rs').write_text('pub fn other() {}\n')
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname="fixture"\nversion="0.1.0"\nedition="2021"\n'
            '[lib]\npath="src/a.rs"\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'fixture')

    def test_directory_scope_only_selects_descendant_rust_files(self):
        self.assertEqual(runner.rust_files(self.repo, scope=self.repo / 'src'),
                         ['src/a.rs', 'src/sub/b.rs'])

    def test_reported_cargo_lock_change_is_preserved(self):
        lock = self.repo / 'fuzz/Cargo.lock'
        lock.parent.mkdir()
        lock.write_text('old\n')
        git(self.repo, 'add', 'fuzz/Cargo.lock')
        git(self.repo, 'commit', '-qm', 'lock fixture')
        lock.write_text('updated\n')
        runner.restore_cargo_lock_snapshot(
            self.repo, {'fuzz/Cargo.lock': b'old\n'}, {'fuzz/Cargo.lock'})
        self.assertEqual(lock.read_text(), 'updated\n')
        runner.restore_cargo_lock_snapshot(self.repo, {'fuzz/Cargo.lock': b'old\n'}, set())
        self.assertEqual(lock.read_text(), 'old\n')

    def test_resume_preserves_reported_cargo_lock_change(self):
        lock = self.repo / 'fuzz/Cargo.lock'
        lock.parent.mkdir()
        lock.write_text('version = 3\n')
        git(self.repo, 'add', 'fuzz/Cargo.lock')
        git(self.repo, 'commit', '-qm', 'lock fixture')
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        lock.write_text('version = 4\n')
        logs = self.repo.parent / f'lock-logs-{self.repo.name}'
        logs.mkdir()
        (logs / 'session-0001.json').write_text(json.dumps({
            'changed_paths': [{'path': 'fuzz/Cargo.lock', 'change': 'MODIFIED'}]}))
        self.assertEqual(runner.restore_equivalent_cargo_locks(self.repo, head, logs), [])
        self.assertEqual(lock.read_text(), 'version = 4\n')

    def test_recovery_recognizes_locked_check_after_unlocked_offline_failure(self):
        self.assertFalse(runner.result_has_unrecovered_cargo_failure({'validations': [
            {'command': 'cargo check --all-targets --manifest-path Cargo.toml --offline',
             'exit_code': 101},
            {'command': 'cargo check --locked --all-targets --manifest-path Cargo.toml',
             'exit_code': 0}]}))
        self.assertTrue(runner.result_has_unrecovered_cargo_failure({'validations': [
            {'command': 'cargo check --locked --all-targets --manifest-path Cargo.toml',
             'exit_code': 101},
            {'command': 'cargo check --all-targets --manifest-path Cargo.toml',
             'exit_code': 0}]}))

    def test_worker_cargo_check_repairs_changed_rust_file_and_retries(self):
        source = self.repo / 'src/a.rs'
        source.write_text('pub fn changed() {}\n')
        calls = []
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[:2] == ['cargo', 'check']:
                calls.append(command)
                return subprocess.CompletedProcess(command, 101 if len(calls) == 1 else 0)
            return real_run(command, **kwargs)

        def repair(command, log_path, prompt, env):
            self.assertIn('src/a.rs', prompt)
            source.write_text('pub fn repaired() {}\n')
            return subprocess.CompletedProcess(command, 0)

        logs = self.repo.parent / f'cargo-repair-{self.repo.name}'
        with patch.object(runner.subprocess, 'run', side_effect=fake_run), \
                patch.object(runner, 'run_codex', side_effect=repair):
            runner.cargo_check(self.repo, 'Cargo.toml', logs, self.repo.parent,
                               os.environ, 'worker-1', {'src/a.rs'})
        self.assertEqual(len(calls), 2)
        self.assertEqual(source.read_text(), 'pub fn repaired() {}\n')

    def test_repo_guard_allows_worktree_changes_but_rejects_head_changes(self):
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (self.repo / 'unrelated.txt').write_text('concurrent change\n')
        runner.assert_repo_head_unchanged(self.repo, head)
        git(self.repo, 'add', 'unrelated.txt')
        git(self.repo, 'commit', '-qm', 'advance head')
        with self.assertRaisesRegex(RuntimeError, 'HEAD 已变化'):
            runner.assert_repo_head_unchanged(self.repo, head)

    def test_baseline_style_check_recognizes_ansi_rustfmt_diff(self):
        crate = self.repo / 'rust'
        style = crate / '.infra/bin/style-check.sh'
        style.parent.mkdir(parents=True)
        style.write_text('#!/bin/sh\nprintf "\\033[31mDiff in %s/src/a.rs:1:\\033[m\\n" "$PWD"\nexit 1\n')
        style.chmod(0o755)
        diagnostics, _ = runner.capture_baseline_style_diagnostics(
            self.repo, 'rust/Cargo.toml', self.repo / 'runtime', os.environ)
        self.assertEqual(diagnostics, {('src/a.rs', 'rustfmt diff')})

    def test_external_path_dependencies_are_mirrored_from_head_layout(self):
        workspace = self.repo.parent
        external = workspace / f'rs-event-bus-{self.repo.name}'
        external.mkdir()
        (external / 'Cargo.toml').write_text(
            '[package]\nname = "qubit-event-bus"\nversion = "0.1.0"\nedition = "2021"\n')
        fixture = self.repo / 'tests/fixtures/consumer'
        fixture.mkdir(parents=True)
        (fixture / 'Cargo.toml').write_text(
            '[package]\nname = "consumer"\nversion = "0.1.0"\nedition = "2021"\n'
            f'[dependencies]\nqubit-event-bus = {{ path = "../../../../{external.name}" }}\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'fixture local path dependency')
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        runtime = workspace / f'runtime-{self.repo.name}'
        runtime.mkdir()
        links = runner.install_external_path_dependencies(self.repo, head, runtime)
        self.assertEqual(links, {external.name: str(external.resolve())})
        self.assertTrue((runtime / external.name).is_symlink())
        self.assertEqual((runtime / external.name / 'Cargo.toml').read_text(),
                         (external / 'Cargo.toml').read_text())

    def test_external_path_dependencies_accept_cargo_multiline_inline_tables(self):
        external = self.repo.parent / f'rs-helper-{self.repo.name}'
        external.mkdir()
        (external / 'Cargo.toml').write_text('[package]\nname = "helper"\nversion = "0.1.0"\n')
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "fixture"\nversion = "0.1.0"\nedition = "2024"\n'
            '[lib]\npath = "src/a.rs"\n'
            '[dependencies]\nhelper = {\n'
            f'  path = "../{external.name}"\n'
            '}\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'add Cargo manifest')
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (self.repo / 'Cargo.toml').write_text('[package]\nname = "dirty"\nversion = "0.1.0"\n')
        baseline_tree = self.repo.parent / f'manifest-head-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(baseline_tree)], check=True)
        runtime = self.repo.parent / f'multiline-runtime-{self.repo.name}'
        runtime.mkdir()
        links = runner.install_external_path_dependencies(self.repo, head, runtime, baseline_tree)
        self.assertEqual(links, {external.name: str(external.resolve())})
        self.assertTrue((runtime / external.name).is_symlink())

    def test_nested_external_dependency_links_whole_sibling_project(self):
        sibling = self.repo.parent / f'rs-metadata-{self.repo.name}'
        child = sibling / 'model-id'
        child.mkdir(parents=True)
        (child / 'Cargo.toml').write_text(
            '[package]\nname = "model-id"\nversion = "0.1.0"\nedition = "2021"\n')
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "fixture"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\npath = "src/a.rs"\n'
            f'[dependencies]\nmodel-id = {{ path = "../{sibling.name}/model-id" }}\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'add nested dependency')
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        runtime = self.repo.parent / f'nested-runtime-{self.repo.name}'
        runtime.mkdir()
        links = runner.install_external_path_dependencies(self.repo, head, runtime)
        self.assertEqual(links, {sibling.name: str(sibling.resolve())})
        self.assertTrue((runtime / sibling.name).is_symlink())
        self.assertTrue((runtime / sibling.name / 'model-id/Cargo.toml').is_file())

    def test_only_new_rust_files_are_enqueued_once(self):
        (self.repo / 'src/new.rs').write_text('pub fn new() {}\n')
        queue = deque(['src/a.rs'])
        seen = {'src/a.rs'}
        added = {'src/new.rs': {'change': 'ADDED'}}
        self.assertEqual(runner.enqueue_new_rust_files(queue, seen, added, self.repo), ['src/new.rs'])
        self.assertEqual(runner.enqueue_new_rust_files(queue, seen, added, self.repo), [])
        modified = {'src/a.rs': {'change': 'MODIFIED'}}
        self.assertEqual(runner.enqueue_new_rust_files(queue, seen, modified, self.repo), [])
        self.assertEqual(list(queue), ['src/a.rs', 'src/new.rs'])
        with self.assertRaisesRegex(RuntimeError, '超过上限'):
            runner.enforce_new_file_limit(101, 1, self.repo)

    def test_shared_paths_are_resolved_by_one_integrator(self):
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        trees = []
        for name in ('integration', 'worker-1', 'worker-2'):
            tree = self.repo.parent / f'{name}-{self.repo.name}'
            subprocess.run(['git', 'clone', '-q', str(self.repo), str(tree)], check=True)
            trees.append(tree)
        integration, first, second = trees
        (first / 'src/a.rs').write_text('pub fn first() {}\n')
        (second / 'src/a.rs').write_text('pub fn second() {}\n')
        approved_paths = [{'src/a.rs', 'src/one.rs'}, {'src/a.rs', 'src/two.rs'}]
        self.assertEqual(runner.shared_paths_for(approved_paths, [first, second], head), {'src/a.rs'})
        runtime = self.repo.parent / f'resolution-{self.repo.name}'
        real_run = subprocess.run
        codex_calls = []

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                codex_calls.append(command)
                prompt = kwargs['input'].decode()
                self.assertIn('worker-1 候选补丁', prompt)
                self.assertIn('worker-2 候选补丁', prompt)
                (integration / 'src/a.rs').write_text('pub fn resolved() {}\n')
                output = Path(command[command.index('--output-last-message') + 1])
                output.write_text(json.dumps({'resolved_paths': [
                    {'path': 'src/a.rs', 'evidence': '已综合两份补丁'}]}), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with patch.object(runner, 'install_inputs'), \
                patch.object(runner.subprocess, 'run', side_effect=fake_run):
            result = runner.resolve_shared_paths(
                integration, [first, second], head,
                [{'src/a.rs'}, {'src/a.rs'}], {'src/a.rs'}, runtime, 'Cargo.toml')
        self.assertEqual(len(codex_calls), 1)
        self.assertEqual(result['resolved_paths'][0]['path'], 'src/a.rs')
        self.assertEqual((integration / 'src/a.rs').read_text(), 'pub fn resolved() {}\n')
        self.assertTrue((runtime / 'shared-patches/worker-1/src/a.rs.patch').is_file())
        self.assertTrue((runtime / 'shared-patches/worker-2/src/a.rs.patch').is_file())

    def test_shared_path_integrator_rejects_unowned_change(self):
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        trees = []
        for name in ('integration', 'worker-1', 'worker-2'):
            tree = self.repo.parent / f'{name}-{self.repo.name}'
            subprocess.run(['git', 'clone', '-q', str(self.repo), str(tree)], check=True)
            trees.append(tree)
        integration, first, second = trees
        for index, worker in enumerate((first, second), 1):
            (worker / 'src/a.rs').write_text(f'pub fn candidate_{index}() {{}}\n')
        runtime = self.repo.parent / f'resolution-{self.repo.name}'
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                (integration / 'src/a.rs').write_text('pub fn resolved() {}\n')
                (integration / 'other.rs').write_text('pub fn unauthorized() {}\n')
                output = Path(command[command.index('--output-last-message') + 1])
                output.write_text(json.dumps({'resolved_paths': [
                    {'path': 'src/a.rs', 'evidence': '已综合补丁'}]}), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with patch.object(runner, 'install_inputs'), \
                patch.object(runner.subprocess, 'run', side_effect=fake_run):
            with self.assertRaisesRegex(ValueError, '未授权路径'):
                runner.resolve_shared_paths(
                    integration, [first, second], head,
                    [{'src/a.rs'}, {'src/a.rs'}], {'src/a.rs'}, runtime, 'Cargo.toml')

    def test_progress_separates_reviewed_skipped_and_cumulative_changes(self):
        states = {1: {'total': 3, 'reviewed': 1, 'skipped': 1, 'main_file': 'src/new.rs',
                      'modified_paths': {'src/a.rs'}, 'clean_paths': set(),
                      'session_changed_paths': ('src/new.rs',)}}
        output = io.StringIO()
        with redirect_stdout(output):
            runner.report_progress(states, workers=True)
        self.assertIn('2/3（66.7%）', output.getvalue())
        self.assertIn('累计改动路径 1', output.getvalue())
        self.assertIn('最近会话改动', output.getvalue())

    def test_cargo_check_covers_all_targets_without_running_tests(self):
        commands = []
        real_run = subprocess.run

        def run(command, **kwargs):
            if command[0] == 'cargo':
                commands.append(command)
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with patch.object(runner.subprocess, 'run', side_effect=run):
            runner.cargo_check(self.repo, 'Cargo.toml', self.repo.parent / f'args-{self.repo.name}',
                               self.repo.parent, os.environ, 'worker-1')
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][:2], ['cargo', 'check'])
        self.assertIn('--all-targets', commands[0])
        self.assertIn('--locked', commands[0])

    def test_failed_stable_rustfmt_check_retries_with_nightly(self):
        result = {'validations': [{'command': 'rustfmt --check --edition 2024 src/a.rs (首次)',
                                   'exit_code': 1, 'evidence': '稳定版无法处理 nightly 配置'}],
                  'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED',
                                     'reason': '格式修正'}]}
        outcomes = [subprocess.CompletedProcess([], 0, '', ''),
                    subprocess.CompletedProcess([], 0, '', '')]
        with patch.object(runner.subprocess, 'run', side_effect=outcomes) as run:
            runner.retry_rustfmt_with_nightly(self.repo, result)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0],
                         ['rustfmt', '+nightly', '--edition', '2024', 'src/a.rs'])
        self.assertEqual(run.call_args_list[1].args[0],
                         ['rustfmt', '+nightly', '--check', '--edition', '2024', 'src/a.rs'])
        self.assertEqual([item['exit_code'] for item in result['validations']], [1, 0, 0])

    def test_failed_rustfmt_check_does_not_format_unreported_children(self):
        result = {'validations': [{'command': 'rustfmt --check --edition 2024 src/a.rs',
                                   'exit_code': 1, 'evidence': '子模块格式检查失败'}],
                  'changed_paths': []}
        with patch.object(runner.subprocess, 'run') as run:
            runner.retry_rustfmt_with_nightly(self.repo, result)
        run.assert_not_called()

    def test_rustfmt_retry_excludes_changed_cargo_lock(self):
        result = {'validations': [{'command': 'rustfmt +nightly --check --edition 2024 src/a.rs',
                                   'exit_code': 1, 'evidence': '格式差异'}],
                  'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'},
                                    {'path': 'fuzz/Cargo.lock', 'change': 'MODIFIED'}]}
        with patch.object(runner.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            runner.retry_rustfmt_with_nightly(self.repo, result)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertNotIn('fuzz/Cargo.lock', call.args[0])

    def test_rustfmt_retry_skips_successful_later_check(self):
        command = 'rustfmt +nightly --check --edition 2024 src/a.rs'
        result = {'validations': [{'command': command, 'exit_code': 1, 'evidence': '格式差异'},
                                  {'command': command, 'exit_code': 0, 'evidence': '复查通过'}],
                  'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'},
                                    {'path': 'fuzz/Cargo.lock', 'change': 'MODIFIED'}]}
        with patch.object(runner.subprocess, 'run') as run:
            runner.retry_rustfmt_with_nightly(self.repo, result)
        run.assert_not_called()

    def test_rustfmt_retry_skips_compound_check_covered_by_later_success(self):
        base = 'rustfmt +nightly --config-path .infra/style/rustfmt.toml --edition 2024 '
        check = base + '--check --config skip_children=true '
        failed = check + 'src/a.rs && ' + check + 'src/sub/b.rs'
        passed = (base + '--config skip_children=true src/a.rs src/sub/b.rs && '
                  + check + 'src/a.rs && ' + check + 'src/sub/b.rs && cargo check --locked')
        result = {'validations': [
            {'command': failed, 'exit_code': 1, 'evidence': '首次检查有格式差异'},
            {'command': passed, 'exit_code': 0, 'evidence': '格式化并复查通过'}],
            'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'},
                              {'path': 'src/sub/b.rs', 'change': 'MODIFIED'}]}
        with patch.object(runner.subprocess, 'run') as run:
            runner.retry_rustfmt_with_nightly(self.repo, result)
        run.assert_not_called()
        self.assertEqual(len(result['validations']), 2)

    def test_rustfmt_retry_does_not_pass_shell_separators_as_paths(self):
        command = ('rustfmt +nightly --check src/a.rs && '
                   'rustfmt +nightly --check src/sub/b.rs')
        result = {'validations': [{'command': command, 'exit_code': 1,
                                   'evidence': '首次检查有格式差异'}],
                  'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'},
                                    {'path': 'src/sub/b.rs', 'change': 'MODIFIED'}]}
        with patch.object(runner.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0)) as run:
            runner.retry_rustfmt_with_nightly(self.repo, result)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertNotIn('&&', call.args[0])

    def test_project_validation_runs_in_order_with_a_fake_cargo(self):
        (self.repo / 'Cargo.toml').write_text('[workspace]\nmembers = []\n')
        (self.repo / 'fuzz/example').mkdir(parents=True)
        (self.repo / 'fuzz/example/Cargo.toml').write_text('[package]\nname = "fuzz-example"\nversion = "0.1.0"\nedition = "2021"\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        command_log = self.repo.parent / f'command-order-{self.repo.name}.txt'
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text(f'#!/bin/sh\nprintf "%s\\n" "{name}" >> "{command_log}"\n')
            script.chmod(0o755)
        fake_bin = self.repo.parent / f'fake-bin-{self.repo.name}'
        fake_bin.mkdir()
        cargo = fake_bin / 'cargo'
        cargo.write_text(f'#!/bin/sh\nprintf "cargo %s\\n" "$*" >> "{command_log}"\n')
        cargo.chmod(0o755)
        env = dict(os.environ, PATH=f'{fake_bin}:{os.environ["PATH"]}')
        report = runner.run_project_validation(self.repo, self.repo.parent / 'validation-runtime',
                                               env, set(), manifest='Cargo.toml')
        self.assertTrue(report['ok'])
        lines = command_log.read_text().splitlines()
        self.assertEqual(lines[0:2], ['align-ci.sh', 'style-check.sh'])
        self.assertIn('--workspace --all-targets --manifest-path Cargo.toml', lines[2])
        self.assertIn('--all-features --message-format=json', lines[3])
        self.assertEqual(lines[4], 'cargo clippy --locked --workspace --all-targets '
                                  '--manifest-path Cargo.toml --all-features '
                                  '--message-format=json -- -D warnings')
        self.assertIn('--all-targets --manifest-path fuzz/example/Cargo.toml', lines[5])

    def test_project_validation_fails_when_required_script_is_missing(self):
        with self.assertRaisesRegex(RuntimeError, 'align-ci.sh'):
            runner.run_project_validation(self.repo, self.repo.parent / 'runtime', os.environ,
                                          set(), manifest='Cargo.toml')

    def test_project_validation_rejects_style_errors_already_in_baseline(self):
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text('#!/bin/sh\nprintf "%s\\n" "error: src/a.rs:1: missing header"\nexit 1\n')
            script.chmod(0o755)
        runtime = self.repo.parent / f'baseline-runtime-{self.repo.name}'
        with patch.object(runner, 'run_codex', return_value=subprocess.CompletedProcess([], 0)) as agent:
            with self.assertRaisesRegex(RuntimeError, '未修改'):
                runner.run_project_validation(
                    self.repo, runtime, os.environ, set(), manifest='Cargo.toml',
                    baseline_diagnostics={('src/a.rs', 'missing header')},
                    reviewed_paths={'src/a.rs'})
        self.assertEqual(agent.call_count, 1)
        report = json.loads((runtime / 'logs/project-validation/validation-results.json').read_text())
        self.assertFalse(report['ok'])
        self.assertEqual(report['commands'][0]['exit_code'], 1)
        self.assertFalse(report['commands'][0].get('accepted_against_baseline', False))

    def test_project_validation_repairs_align_and_style_until_both_pass(self):
        source = self.repo / 'src/a.rs'
        source.write_text('pub fn a() {} // redirect\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        align = infra / 'align-ci.sh'
        align.write_text('#!/bin/sh\n'
                         'if ! head -n 1 src/a.rs | grep -q "^// header$"; then\n'
                         '  printf "%s\\n" "error: src/a.rs:1: missing header"\n'
                         '  exit 1\nfi\n')
        align.chmod(0o755)
        style = infra / 'style-check.sh'
        style.write_text('#!/bin/sh\n'
                         'if grep -q redirect src/a.rs; then\n'
                         '  printf "%s\\n" "error: src/a.rs:2: redirect"\n'
                         '  exit 1\nfi\n')
        style.chmod(0o755)
        fake_bin = self.repo.parent / f'fake-cargo-{self.repo.name}'
        fake_bin.mkdir()
        cargo = fake_bin / 'cargo'
        cargo.write_text('#!/bin/sh\nexit 0\n')
        cargo.chmod(0o755)
        env = dict(os.environ, PATH=f'{fake_bin}:{os.environ["PATH"]}')
        repaired = []

        def repair(command, log_path, prompt, _env):
            repaired.append(prompt)
            if len(repaired) == 1:
                source.write_text('// header\npub fn a() {} // redirect\n')
            else:
                source.write_text('// header\npub fn a() {}\n')
            log_path.write_text('repair completed\n')
            return subprocess.CompletedProcess(command, 0)

        approved = set()
        runtime = self.repo.parent / f'repair-runtime-{self.repo.name}'
        with patch.object(runner, 'run_codex', side_effect=repair):
            report = runner.run_project_validation(
                self.repo, runtime, env, approved, manifest='Cargo.toml',
                baseline_diagnostics={('src/a.rs', 'missing header'), ('src/a.rs', 'redirect')},
                reviewed_paths={'src/a.rs'})
        self.assertTrue(report['ok'])
        self.assertEqual(len(repaired), 2)
        self.assertEqual(approved, {'src/a.rs'})
        self.assertIn('基线', repaired[0])
        self.assertTrue(all(item['exit_code'] == 0 for item in report['commands']))

    def test_project_validation_repairs_compile_and_clippy_failures_before_success(self):
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text('#!/bin/sh\nexit 0\n')
            script.chmod(0o755)
        source = self.repo / 'src/a.rs'
        real_run = subprocess.run
        for failing_stage in ('check', 'clippy'):
            with self.subTest(stage=failing_stage):
                source.write_text('pub fn broken() {}\n')
                calls = []

                def run(command, **kwargs):
                    if command[0] == 'cargo':
                        calls.append(command[1])
                        failed = command[1] == failing_stage and 'broken' in source.read_text()
                        if failed:
                            kwargs['stdout'].write(b'error: src/a.rs:1: invalid Rust or double_must_use\n')
                        return subprocess.CompletedProcess(command, 101 if failed else 0)
                    if str(command[0]).endswith(('/align-ci.sh', '/style-check.sh')):
                        calls.append(Path(command[0]).stem)
                    return real_run(command, **kwargs)

                def repair(command, log_path, prompt, _env):
                    self.assertIn('src/a.rs', prompt)
                    self.assertIn('完整日志', prompt)
                    self.assertIn('已获用户授权', prompt)
                    self.assertIn('不要请求工作区或基线确认', prompt)
                    source.write_text('pub fn fixed() {}\n')
                    log_path.write_text('repaired\n')
                    return subprocess.CompletedProcess(command, 0)

                runtime = self.repo.parent / f'{failing_stage}-repair-{self.repo.name}'
                approved = set()
                with patch.object(runner.subprocess, 'run', side_effect=run), \
                        patch.object(runner, 'run_codex', side_effect=repair) as agent:
                    report = runner.run_project_validation(
                        self.repo, runtime, os.environ, approved, manifest='Cargo.toml',
                        reviewed_paths={'src/a.rs'})
                self.assertTrue(report['ok'])
                self.assertEqual(agent.call_count, 1)
                self.assertEqual(approved, {'src/a.rs'})
                first_pass = ['align-ci', 'style-check', 'check']
                if failing_stage == 'clippy':
                    first_pass.extend(['check', 'clippy'])
                self.assertEqual(calls, first_pass + ['align-ci', 'style-check', 'check', 'check', 'clippy'])
                clippy = report['commands'][-1]['command']
                self.assertEqual(clippy, ['cargo', 'clippy', '--locked', '--workspace',
                                         '--all-targets', '--manifest-path', 'Cargo.toml',
                                         '--all-features', '--message-format=json', '--', '-D', 'warnings'])

    def test_project_validation_repairs_unstructured_align_failure(self):
        source = self.repo / 'src/a.rs'
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        align = infra / 'align-ci.sh'
        align.write_text('#!/bin/sh\n'
                         'if ! grep -q fixed src/a.rs; then\n'
                         '  printf "%s\\n" "alignment failed"\n'
                         '  exit 1\nfi\n')
        align.chmod(0o755)
        style = infra / 'style-check.sh'
        style.write_text('#!/bin/sh\nexit 0\n')
        style.chmod(0o755)
        fake_bin = self.repo.parent / f'fake-cargo-{self.repo.name}'
        fake_bin.mkdir()
        cargo = fake_bin / 'cargo'
        cargo.write_text('#!/bin/sh\nexit 0\n')
        cargo.chmod(0o755)
        env = dict(os.environ, PATH=f'{fake_bin}:{os.environ["PATH"]}')

        def repair(command, log_path, prompt, _env):
            source.write_text('pub fn fixed() {}\n')
            log_path.write_text('repair completed\n')
            return subprocess.CompletedProcess(command, 0)

        with patch.object(runner, 'run_codex', side_effect=repair) as agent:
            report = runner.run_project_validation(
                self.repo, self.repo.parent / f'unstructured-runtime-{self.repo.name}', env,
                set(), manifest='Cargo.toml', reviewed_paths={'src/a.rs'})
        self.assertTrue(report['ok'])
        self.assertEqual(agent.call_count, 1)

    def test_project_validation_stops_when_agent_changes_unreviewed_file(self):
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text('#!/bin/sh\nprintf "%s\\n" "error: src/a.rs:1: missing header"\nexit 1\n')
            script.chmod(0o755)

        def repair(command, log_path, prompt, _env):
            (self.repo / 'src/sub/b.rs').write_text('pub fn unrelated() {}\n')
            log_path.write_text('repair completed\n')
            return subprocess.CompletedProcess(command, 0)

        approved = set()
        with patch.object(runner, 'run_codex', side_effect=repair):
            with self.assertRaisesRegex(RuntimeError, '审查范围外'):
                runner.run_project_validation(
                    self.repo, self.repo.parent / f'scope-runtime-{self.repo.name}',
                    os.environ, approved, manifest='Cargo.toml',
                    reviewed_paths={'src/a.rs'})
        self.assertEqual(approved, set())

    def test_project_validation_stops_when_same_error_survives_repair(self):
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text('#!/bin/sh\nprintf "%s\\n" "error: src/a.rs:1: missing header"\nexit 1\n')
            script.chmod(0o755)

        def repair(command, log_path, prompt, _env):
            (self.repo / 'src/a.rs').write_text('pub fn still_unfixed() {}\n')
            log_path.write_text('repair completed\n')
            return subprocess.CompletedProcess(command, 0)

        with patch.object(runner, 'run_codex', side_effect=repair) as agent:
            with self.assertRaisesRegex(RuntimeError, '仍报告相同风格问题'):
                runner.run_project_validation(
                    self.repo, self.repo.parent / f'cycle-runtime-{self.repo.name}',
                    os.environ, set(), manifest='Cargo.toml',
                    reviewed_paths={'src/a.rs'})
        self.assertEqual(agent.call_count, 1)

    def test_write_back_applies_only_approved_content(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (integration / 'src/a.rs').write_text('pub fn fixed() {}\n')
        runtime = self.repo.parent / f'runtime-{self.repo.name}'
        runner.write_back(self.repo, integration, head, runtime, {'src/a.rs'})
        self.assertEqual((self.repo / 'src/a.rs').read_text(), 'pub fn fixed() {}\n')

    def test_write_back_preserves_unrelated_worktree_changes(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (integration / 'src/a.rs').write_text('pub fn fixed() {}\n')
        unrelated = self.repo / 'unrelated.txt'
        unrelated.write_text('concurrent change\n')
        runtime = self.repo.parent / f'runtime-{self.repo.name}'
        runner.write_back(self.repo, integration, head, runtime, {'src/a.rs'})
        self.assertEqual((self.repo / 'src/a.rs').read_text(), 'pub fn fixed() {}\n')
        self.assertEqual(unrelated.read_text(), 'concurrent change\n')

    def test_write_back_accepts_unrelated_commit_after_review_started(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (integration / 'src/a.rs').write_text('pub fn fixed() {}\n')
        (self.repo / 'other.rs').write_text('pub fn updated() {}\n')
        git(self.repo, 'add', 'other.rs')
        git(self.repo, 'commit', '-qm', 'unrelated concurrent commit')
        runtime = self.repo.parent / f'runtime-{self.repo.name}'
        runner.write_back(self.repo, integration, head, runtime, {'src/a.rs'})
        self.assertEqual((self.repo / 'src/a.rs').read_text(), 'pub fn fixed() {}\n')
        self.assertEqual((self.repo / 'other.rs').read_text(), 'pub fn updated() {}\n')

    def test_write_back_rejects_conflicting_commit_after_review_started(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (integration / 'src/a.rs').write_text('pub fn fixed() {}\n')
        (self.repo / 'src/a.rs').write_text('pub fn concurrent() {}\n')
        git(self.repo, 'add', 'src/a.rs')
        git(self.repo, 'commit', '-qm', 'conflicting concurrent commit')
        with self.assertRaisesRegex(RuntimeError, '冲突'):
            runner.write_back(self.repo, integration, head,
                              self.repo.parent / f'runtime-{self.repo.name}', {'src/a.rs'})
        self.assertEqual((self.repo / 'src/a.rs').read_text(), 'pub fn concurrent() {}\n')

    def test_write_back_with_no_review_edits_allows_unrelated_commit(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (self.repo / 'other.rs').write_text('pub fn updated() {}\n')
        git(self.repo, 'add', 'other.rs')
        git(self.repo, 'commit', '-qm', 'unrelated concurrent commit')
        runner.write_back(self.repo, integration, head,
                          self.repo.parent / f'runtime-{self.repo.name}', set())

    def test_write_back_accepts_identical_existing_change(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (integration / 'src/a.rs').write_text('pub fn fixed() {}\n')
        (integration / 'src/sub/b.rs').write_text('pub fn also_fixed() {}\n')
        (self.repo / 'src/a.rs').write_text('pub fn fixed() {}\n')
        runtime = self.repo.parent / f'runtime-{self.repo.name}'
        runner.write_back(self.repo, integration, head, runtime,
                          {'src/a.rs', 'src/sub/b.rs'})
        self.assertEqual((self.repo / 'src/sub/b.rs').read_text(), 'pub fn also_fixed() {}\n')
        self.assertNotIn(b'src/a.rs', (runtime / 'final.patch').read_bytes())

    def test_write_back_rejects_different_existing_change(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (integration / 'src/a.rs').write_text('pub fn fixed() {}\n')
        (self.repo / 'src/a.rs').write_text('pub fn different() {}\n')
        with self.assertRaisesRegex(RuntimeError, '已有改动路径冲突'):
            runner.write_back(self.repo, integration, head,
                              self.repo.parent / f'runtime-{self.repo.name}', {'src/a.rs'})

    def test_validation_resume_accepts_completed_checks_before_writeback(self):
        validated = {'ok': True, 'commands': [
            {'name': name, 'exit_code': 0} for name in
            ('align-ci', 'style-check', 'workspace-cargo-check', 'workspace-clippy')]
            + [{'name': 'fuzz-cargo-check-1', 'exit_code': 101,
                'accepted_against_baseline': True}]}
        self.assertEqual(runner.project_validation_resume_state(validated), 'validated')
        stale_style = {'ok': True, 'commands': [
            {'name': 'align-ci', 'exit_code': 1, 'accepted_against_baseline': True}]}
        self.assertEqual(runner.project_validation_resume_state(stale_style), 'failed')
        self.assertEqual(runner.project_validation_resume_state(
            {'ok': False, 'commands': [{'exit_code': 101}]}), 'failed')
        self.assertIsNone(runner.project_validation_resume_state(
            {'ok': True, 'commands': [{'exit_code': 101}]}))

    def test_validation_resume_reruns_legacy_report_without_clippy(self):
        legacy = {'ok': True, 'commands': [
            {'name': name, 'exit_code': 0}
            for name in ('align-ci', 'style-check', 'workspace-cargo-check')]}
        self.assertEqual(runner.project_validation_resume_state(legacy), 'failed')

    def test_write_back_rejects_paths_outside_approval(self):
        integration = self.repo.parent / f'integration-{self.repo.name}'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(integration)], check=True)
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (integration / 'src/a.rs').write_text('pub fn changed() {}\n')
        with self.assertRaisesRegex(RuntimeError, '超出核准范围'):
            runner.write_back(self.repo, integration, head,
                              self.repo.parent / f'runtime-{self.repo.name}', set())
        self.assertEqual((self.repo / 'src/a.rs').read_text(), 'pub fn a() {}\n')

    def test_review_file_parses_and_returns_structured_codex_result(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        rule_ids = review_state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(rule_ids)],
            'inline_tests': [], 'read_paths': ['src/a.rs'], 'changed_paths': [],
            'unresolved': [], 'validations': []}
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                prompt = kwargs['input'].decode()
                self.assertIn('完整统一规范已从 GitHub main 确认', prompt)
                self.assertNotIn('project_guidance:', prompt)
                output_path = Path(command[command.index('--output-last-message') + 1])
                output_path.write_text(json.dumps(result), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with patch.object(runner.subprocess, 'run', side_effect=fake_run):
            review, _ = runner.review_file(self.repo, 'src/a.rs', runner.SCHEMA,
                                           self.repo.parent / f'logs-{self.repo.name}',
                                           'review', env=os.environ)
        self.assertEqual(review['result']['main_file'], 'src/a.rs')
        self.assertEqual(review['changes'], {})

    def test_review_persists_snapshot_types_for_resume_queue(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'cargo fixture')
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(review_state.rule_ids())],
            'inline_tests': [], 'read_paths': ['src/a.rs'],
            'changed_paths': [{'path': 'src/new.rs', 'change': 'MODIFIED',
                               'reason': '新增辅助模块'}],
            'unresolved': [], 'validations': []}
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                (self.repo / 'src/new.rs').write_text('pub fn new() {}\n')
                output_path = Path(command[command.index('--output-last-message') + 1])
                output_path.write_text(json.dumps(result), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        log_dir = self.repo.parent / f'logs-snapshot-{self.repo.name}'
        with patch.object(runner.subprocess, 'run', side_effect=fake_run):
            review, log_path = runner.review_file(self.repo, 'src/a.rs', runner.SCHEMA,
                                                  log_dir, 'fix', env=os.environ)
        self.assertEqual(review['changes']['src/new.rs']['change'], 'ADDED')
        self.assertEqual(json.loads(log_path.with_suffix('.json').read_text())
                         ['changed_paths'][0]['change'], 'MODIFIED')
        self.assertEqual(json.loads(log_path.with_suffix('.validated.json').read_text())
                         ['changed_paths'][0]['change'], 'ADDED')
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs'], log_dir)
        self.assertEqual((pending, approved, reviewed), (['src/new.rs'], {'src/new.rs'}, 1))

    def test_review_retries_incomplete_changed_path_report_without_approving_it(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'cargo fixture')
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(review_state.rule_ids())],
            'inline_tests': [], 'read_paths': ['src/a.rs', 'src/sub/b.rs'],
            'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED',
                               'reason': '更新主文件'}],
            'unresolved': [], 'validations': []}
        calls = 0
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            nonlocal calls
            if command[0] != 'codex':
                return real_run(command, **kwargs)
            calls += 1
            if calls == 1:
                (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
                (self.repo / 'src/sub/b.rs').write_text('pub fn related() {}\n')
            else:
                self.assertIn('src/sub/b.rs', kwargs['input'].decode())
                result['changed_paths'].append({
                    'path': 'src/sub/b.rs', 'change': 'MODIFIED',
                    'reason': '补全同一会话修改的关联文件'})
            output_path = Path(command[command.index('--output-last-message') + 1])
            output_path.write_text(json.dumps(result), encoding='utf-8')
            return subprocess.CompletedProcess(command, 0)

        log_dir = self.repo.parent / f'logs-missing-path-{self.repo.name}'
        with patch.object(runner.subprocess, 'run', side_effect=fake_run):
            review, log_path = runner.review_file(self.repo, 'src/a.rs', runner.SCHEMA,
                                                  log_dir, 'fix', env=os.environ)
        self.assertEqual(calls, 2)
        self.assertEqual(set(review['changes']), {'src/a.rs', 'src/sub/b.rs'})
        self.assertEqual(set(json.loads(log_path.with_suffix('.validated.json').read_text())
                             ['changed_paths'][index]['path'] for index in range(2)),
                         {'src/a.rs', 'src/sub/b.rs'})

    def test_review_file_rejects_agent_lock_update_and_preserves_evidence(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        lock = self.repo / 'Cargo.lock'
        lock.write_text('version = 3\n')
        git(self.repo, 'add', 'Cargo.toml', 'Cargo.lock')
        git(self.repo, 'commit', '-qm', 'cargo fixture')
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(review_state.rule_ids())],
            'inline_tests': [], 'read_paths': ['src/a.rs', 'Cargo.lock'],
            'changed_paths': [{'path': 'Cargo.lock', 'change': 'MODIFIED',
                               'reason': '更新过期的依赖锁定版本'}],
            'unresolved': [],
            'validations': [{'command': 'cargo check --locked --all-targets --manifest-path Cargo.toml',
                             'exit_code': 0, 'evidence': '更新锁文件后通过'}]}
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                lock.write_text('version = 4\n')
                output_path = Path(command[command.index('--output-last-message') + 1])
                output_path.write_text(json.dumps(result), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with patch.object(runner.subprocess, 'run', side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, '固定的依赖输入'):
                runner.review_file(self.repo, 'src/a.rs', runner.SCHEMA,
                                   self.repo.parent / f'lock-review-{self.repo.name}',
                                   'fix', env=os.environ)
        self.assertEqual(lock.read_text(), 'version = 4\n')

    def test_review_file_retries_rate_limit_without_workspace_changes(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(review_state.rule_ids())],
            'inline_tests': [], 'read_paths': ['src/a.rs'], 'changed_paths': [],
            'unresolved': [], 'validations': []}
        real_run = subprocess.run
        calls = []

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                calls.append(command)
                if len(calls) == 1:
                    kwargs['stdout'].write(b'ERROR: exceeded retry limit, last status: 429 Too Many Requests\n')
                    return subprocess.CompletedProcess(command, 1)
                output_path = Path(command[command.index('--output-last-message') + 1])
                output_path.write_text(json.dumps(result), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        log_dir = self.repo.parent / f'logs-rate-limit-{self.repo.name}'
        with patch.object(runner.subprocess, 'run', side_effect=fake_run), \
             patch.object(runner.time, 'sleep') as sleep:
            review, log_path = runner.review_file(self.repo, 'src/a.rs', runner.SCHEMA,
                                                  log_dir, 'review', env=os.environ)
        self.assertEqual(review['changes'], {})
        self.assertEqual(len(calls), 2)
        self.assertEqual(log_path, log_dir / 'session-0002.log')
        self.assertTrue((log_dir / 'session-0001.log').is_file())
        sleep.assert_called_once()

    def test_review_file_does_not_retry_rate_limit_after_workspace_change(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        real_run = subprocess.run
        calls = []

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                calls.append(command)
                (self.repo / 'src/a.rs').write_text('pub fn changed() {}\n')
                kwargs['stdout'].write(b'ERROR: exceeded retry limit, last status: 429 Too Many Requests\n')
                return subprocess.CompletedProcess(command, 1)
            return real_run(command, **kwargs)

        with patch.object(runner.subprocess, 'run', side_effect=fake_run), \
             patch.object(runner.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, '未自动重试'):
                runner.review_file(self.repo, 'src/a.rs', runner.SCHEMA,
                                   self.repo.parent / f'logs-changed-{self.repo.name}',
                                   'fix', env=os.environ)
        self.assertEqual(len(calls), 1)
        sleep.assert_not_called()

    def test_review_file_retries_reported_change_without_actual_diff(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(review_state.rule_ids())],
            'inline_tests': [], 'read_paths': ['src/a.rs'], 'changed_paths': [],
            'unresolved': [], 'validations': []}
        calls = []
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                calls.append(kwargs['input'].decode())
                reported = dict(result)
                if len(calls) == 1:
                    reported['changed_paths'] = [
                        {'path': 'src/a.rs', 'change': 'MODIFIED', 'reason': '误报格式改动'}]
                output_path = Path(command[command.index('--output-last-message') + 1])
                output_path.write_text(json.dumps(reported), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        log_dir = self.repo.parent / f'logs-invalid-result-{self.repo.name}'
        with patch.object(runner.subprocess, 'run', side_effect=fake_run):
            review, log_path = runner.review_file(self.repo, 'src/a.rs', runner.SCHEMA,
                                                  log_dir, 'review', env=os.environ)
        self.assertEqual(review['changes'], {})
        self.assertEqual(log_path, log_dir / 'session-0002.log')
        self.assertEqual(len(calls), 2)
        self.assertIn('工作树与调用前完全相同', calls[1])

    def test_recover_worker_queue_retries_unconfirmed_final_result(self):
        log_dir = self.repo.parent / f'resume-invalid-result-{self.repo.name}'
        log_dir.mkdir()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        (log_dir / 'session-0001.log').write_text('completed\n')
        (log_dir / 'session-0001.json').write_text(json.dumps({
            'main_file': 'src/a.rs', 'unresolved': [],
            'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'}]}))
        (log_dir / 'session-0002.log').write_text('completed\n')
        (log_dir / 'session-0002.json').write_text(json.dumps({
            'main_file': 'src/sub/b.rs', 'unresolved': [],
            'changed_paths': [{'path': 'src/sub/b.rs', 'change': 'MODIFIED'}]}))
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs', 'src/sub/b.rs'], log_dir)
        self.assertEqual((pending, approved, reviewed), (['src/sub/b.rs'], {'src/a.rs'}, 1))

    def test_recover_worker_queue_keeps_actual_edit_when_reported_lock_was_restored(self):
        log_dir = self.repo.parent / f'resume-restored-lock-{self.repo.name}'
        log_dir.mkdir()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        (log_dir / 'session-0001.log').write_text('completed\n')
        (log_dir / 'session-0001.json').write_text(json.dumps({
            'main_file': 'src/a.rs', 'unresolved': [],
            'changed_paths': [
                {'path': 'src/a.rs', 'change': 'MODIFIED'},
                {'path': 'Cargo.lock', 'change': 'MODIFIED'}]}))
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs'], log_dir)
        self.assertEqual((pending, approved, reviewed),
                         (['src/a.rs'], {'src/a.rs'}, 0))

    def test_recover_worker_queue_accepts_retry_after_restored_lock(self):
        log_dir = self.repo.parent / f'retry-restored-lock-{self.repo.name}'
        log_dir.mkdir()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        for number, paths in [(1, ['src/a.rs', 'Cargo.lock']), (2, [])]:
            stem = f'session-{number:04d}'
            (log_dir / f'{stem}.log').write_text('completed\n')
            (log_dir / f'{stem}.json').write_text(json.dumps({
                'main_file': 'src/a.rs', 'unresolved': [],
                'changed_paths': [{'path': path, 'change': 'MODIFIED'} for path in paths]}))
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs'], log_dir)
        self.assertEqual((pending, approved, reviewed), ([], {'src/a.rs'}, 1))

    def test_recover_worker_queue_keeps_completed_reviews_and_pending_file(self):
        log_dir = self.repo.parent / f'resume-logs-{self.repo.name}'
        log_dir.mkdir()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        (log_dir / 'session-0001.log').write_text('completed\n')
        (log_dir / 'session-0001.json').write_text(json.dumps({
            'main_file': 'src/a.rs', 'unresolved': [],
            'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'}]}))
        (log_dir / 'session-0002.log').write_text(
            'ERROR: exceeded retry limit, last status: 429 Too Many Requests\n')
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs', 'src/sub/b.rs'], log_dir)
        self.assertEqual(pending, ['src/sub/b.rs'])
        self.assertEqual(approved, {'src/a.rs'})
        self.assertEqual(reviewed, 1)

    def test_recover_worker_queue_retries_final_failed_cargo_check(self):
        log_dir = self.repo.parent / f'resume-cargo-{self.repo.name}'
        log_dir.mkdir()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        (log_dir / 'session-0001.log').write_text('completed\n')
        (log_dir / 'session-0001.json').write_text(json.dumps({
            'main_file': 'src/a.rs', 'unresolved': [],
            'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'}],
            'validations': [{'command': 'cargo check --locked --all-targets',
                             'exit_code': 101}]}))
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs'], log_dir)
        self.assertEqual((pending, approved, reviewed), (['src/a.rs'], {'src/a.rs'}, 0))

    def test_recover_worker_queue_retries_repeated_failed_cargo_check(self):
        log_dir = self.repo.parent / f'resume-repeated-cargo-{self.repo.name}'
        log_dir.mkdir()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        for number in (1, 2):
            stem = f'session-{number:04d}'
            (log_dir / f'{stem}.log').write_text('completed\n')
            (log_dir / f'{stem}.json').write_text(json.dumps({
                'main_file': 'src/a.rs', 'unresolved': [],
                'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED'}],
                'validations': [{'command': 'cargo check --locked --all-targets',
                                 'exit_code': 101}]}))
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs'], log_dir)
        self.assertEqual((pending, approved, reviewed), (['src/a.rs'], {'src/a.rs'}, 0))

    def test_recover_worker_queue_rejects_unapproved_workspace_changes(self):
        log_dir = self.repo.parent / f'resume-unapproved-{self.repo.name}'
        log_dir.mkdir()
        (log_dir / 'session-0001.log').write_text('ERROR: last status: 429 Too Many Requests\n')
        (self.repo / 'src/a.rs').write_text('pub fn unreported() {}\n')
        with self.assertRaisesRegex(RuntimeError, '未核准改动'):
            runner.recover_worker_queue(self.repo, ['src/a.rs'], log_dir)

    def test_repeated_alignment_preserves_earlier_approved_paths_for_resume(self):
        log_dir = self.repo.parent / f'resume-alignment-{self.repo.name}'
        align_dir = log_dir / 'align-ci'
        align_dir.mkdir(parents=True)
        (log_dir / 'session-0001.log').write_text('completed\n')
        (log_dir / 'session-0001.json').write_text(json.dumps({
            'main_file': 'src/a.rs', 'unresolved': [], 'changed_paths': []}))
        (align_dir / 'alignment-result.json').write_text(json.dumps({
            'changed_paths': ['src/sub/b.rs']}))
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        script = infra / 'align-ci.sh'
        script.write_text('#!/bin/sh\nexit 0\n')
        script.chmod(0o755)
        git(self.repo, 'add', '.infra/bin/align-ci.sh')
        git(self.repo, 'commit', '-qm', 'alignment fixture')
        (self.repo / 'src/sub/b.rs').write_text('pub fn aligned() {}\n')
        runner.align_worker(1, self.repo, log_dir, 'Cargo.toml')
        self.assertEqual(runner.recover_worker_queue(self.repo, ['src/a.rs'], log_dir),
                         ([], {'src/sub/b.rs'}, 1))

    def test_baseline_alignment_repair_records_new_file_for_resume(self):
        log_dir = self.repo.parent / f'baseline-alignment-{self.repo.name}'
        log_dir.mkdir()
        (log_dir / 'session-0001.log').write_text('completed\n')
        (log_dir / 'session-0001.json').write_text(json.dumps({
            'main_file': 'src/a.rs', 'unresolved': [], 'changed_paths': []}))
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        script = infra / 'align-ci.sh'
        script.write_text('#!/bin/sh\nprintf "%s\\n" "error: src/a.rs:1: missing header"\nexit 1\n')
        script.chmod(0o755)
        git(self.repo, 'add', '.infra/bin/align-ci.sh')
        git(self.repo, 'commit', '-qm', 'alignment fixture')

        def repair(command, log_path, prompt, env):
            (self.repo / 'src/new.rs').write_text('pub fn repaired() {}\n')
            log_path.write_text('repair completed\n')
            return subprocess.CompletedProcess(command, 0)

        with patch.object(runner, 'run_codex', side_effect=repair):
            approved = runner.align_worker(1, self.repo, log_dir, 'Cargo.toml',
                                           baseline_diagnostics={('src/a.rs', 'missing header')})
        self.assertEqual(approved, {'src/new.rs'})
        self.assertEqual(runner.recover_worker_queue(self.repo, ['src/a.rs'], log_dir),
                         ([], {'src/new.rs'}, 1))

    def test_resume_of_completed_run_reports_completion_without_worktrees(self):
        runtime = self.repo.parent / f'completed-runtime-{self.repo.name}'
        runtime.mkdir()
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        (runtime / 'manifest.json').write_text(json.dumps({
            'repo': str(self.repo), 'head': head,
            'integration': str(runtime / 'integration'),
            'workers': [str(runtime / 'worker-1')],
            'groups': [['src/a.rs']]}))
        (runtime / 'writeback.json').write_text(json.dumps({
            'paths': ['src/a.rs'], 'verified_by_status': True}))
        output = io.StringIO()
        with redirect_stdout(output):
            runner.resume_worktree_run(runtime, None, {})
        self.assertIn('运行已完成', output.getvalue())

    def test_completed_run_checks_reviewed_content_and_allows_unrelated_edit(self):
        runtime = self.repo.parent / f'completed-content-runtime-{self.repo.name}'
        runtime.mkdir()
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        (self.repo / 'src/a.rs').write_text('pub fn reviewed() {}\n')
        expected = review_state.capture_state(self.repo, ['src/a.rs'])['paths']['src/a.rs']
        (runtime / 'manifest.json').write_text(json.dumps({
            'repo': str(self.repo), 'head': head,
            'integration': str(runtime / 'integration'),
            'workers': [str(runtime / 'worker-1')],
            'groups': [['src/a.rs']]}))
        (runtime / 'writeback.json').write_text(json.dumps({
            'paths': ['src/a.rs'], 'verified_by_status': True,
            'path_states': {'src/a.rs': {key: expected[key]
                                         for key in ('kind', 'mode', 'digest')}}}))
        (self.repo / 'other.rs').write_text('pub fn unrelated() {}\n')
        with redirect_stdout(io.StringIO()):
            runner.resume_worktree_run(runtime, None, {})
        (self.repo / 'src/a.rs').write_text('pub fn changed_again() {}\n')
        with self.assertRaisesRegex(RuntimeError, '回写内容'):
            runner.resume_worktree_run(runtime, None, {})

    def test_resume_keeps_worker_baseline_after_unrelated_repo_commit(self):
        runtime = self.repo.parent / f'changed-head-runtime-{self.repo.name}'
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "resume-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'cargo fixture')
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        integration, workers = runner.create_worktrees(self.repo, head, 1, runtime)
        self.addCleanup(lambda: runner.remove_worktrees(
            self.repo, runtime, [integration, *workers]))
        baseline_log = runtime / 'baseline.log'
        baseline_log.write_text('baseline\n')
        (runtime / 'manifest.json').write_text(json.dumps({
            'repo': str(self.repo), 'head': head,
            'integration': str(integration), 'workers': [str(workers[0])],
            'groups': [['src/a.rs']], 'manifest': 'Cargo.toml',
            'baseline_style_diagnostics': [], 'baseline_style_log': str(baseline_log)}))
        (self.repo / 'other.rs').write_text('pub fn updated() {}\n')
        git(self.repo, 'add', 'other.rs')
        git(self.repo, 'commit', '-qm', 'unrelated concurrent commit')
        with patch.object(runner, 'preflight_run', side_effect=RuntimeError('reached preflight')):
            with self.assertRaisesRegex(RuntimeError, 'reached preflight'):
                runner.resume_worktree_run(runtime, None, {})

    def test_recover_worker_queue_skips_intermediate_rate_limit_log(self):
        log_dir = self.repo.parent / f'resume-rate-limit-{self.repo.name}'
        log_dir.mkdir()
        (log_dir / 'session-0001.log').write_text('ERROR: last status: 429 Too Many Requests\n')
        (log_dir / 'session-0002.log').write_text('completed\n')
        (log_dir / 'session-0002.json').write_text(json.dumps({
            'main_file': 'src/a.rs', 'unresolved': [], 'changed_paths': []}))
        (log_dir / 'cargo-check.log').write_text('Finished\n')
        pending, approved, reviewed = runner.recover_worker_queue(
            self.repo, ['src/a.rs'], log_dir)
        self.assertEqual((pending, approved, reviewed), ([], set(), 1))

    def test_nested_crate_review_uses_existing_project_validation_scripts(self):
        (self.repo / 'fuzz').mkdir()
        (self.repo / 'fuzz/Cargo.toml').write_text(
            '[package]\nname = "fuzz-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        (self.repo / 'fuzz/target.rs').write_text('fn target() {}\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            (infra / name).write_text('#!/bin/sh\n')
        style = self.repo / '.infra/style'
        style.mkdir(parents=True)
        (style / 'rustfmt.toml').write_text('edition = "2024"\n')
        result = {
            'main_file': 'fuzz/target.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(review_state.rule_ids())],
            'inline_tests': [], 'read_paths': ['fuzz/target.rs'], 'changed_paths': [],
            'unresolved': [], 'validations': []}
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                prompt = kwargs['input'].decode()
                self.assertIn('项目级脚本入口（相对于 worktree 根目录）: .infra/bin/align-ci.sh, '
                              '.infra/bin/style-check.sh', prompt)
                self.assertIn('rustfmt +nightly --config-path .infra/style/rustfmt.toml', prompt)
                output_path = Path(command[command.index('--output-last-message') + 1])
                output_path.write_text(json.dumps(result), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with patch.object(runner.subprocess, 'run', side_effect=fake_run):
            runner.review_file(self.repo, 'fuzz/target.rs', runner.SCHEMA,
                               self.repo.parent / f'logs-fuzz-{self.repo.name}',
                               'review', env=os.environ)

    def test_root_directory_targets_use_root_manifest_and_project_scripts(self):
        (self.repo / 'Cargo.toml').write_text('[workspace]\nmembers = []\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            (infra / name).write_text('#!/bin/sh\n')
        for directory in ('src', 'tests', 'fuzz', 'bench', 'benches', 'miro'):
            with self.subTest(directory=directory):
                target = self.repo / directory / 'target.rs'
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('fn target() {}\n')
                manifest = runner.cargo_manifest(self.repo, target)
                self.assertEqual(manifest, 'Cargo.toml')
                self.assertEqual(runner.project_infra_root(self.repo, manifest), self.repo)
        for directory in ('fuzz', 'bench', 'miro'):
            with self.subTest(nested_crate=directory):
                (self.repo / directory / 'Cargo.toml').write_text(
                    f'[package]\nname = "{directory}"\nversion = "0.1.0"\n')
                manifest = runner.cargo_manifest(self.repo, self.repo / directory / 'target.rs')
                self.assertEqual(manifest, f'{directory}/Cargo.toml')
                self.assertEqual(runner.project_infra_root(self.repo, manifest), self.repo)

    def test_nested_crate_baseline_uses_ancestor_project_script(self):
        nested = self.repo / 'miro'
        nested.mkdir()
        (nested / 'Cargo.toml').write_text('[package]\nname = "miro"\nversion = "0.1.0"\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        script = infra / 'style-check.sh'
        script.write_text('#!/bin/sh\nexit 0\n')
        script.chmod(0o755)
        (infra / 'align-ci.sh').write_text('#!/bin/sh\nexit 0\n')
        runtime = self.repo / 'runtime'
        diagnostics, _ = runner.capture_baseline_style_diagnostics(
            self.repo, 'miro/Cargo.toml', runtime, os.environ)
        self.assertEqual(diagnostics, set())

    def test_child_crate_uses_its_manifest_and_parent_project_infra(self):
        (self.repo / 'Cargo.toml').write_text('[workspace]\nmembers = ["derive"]\n')
        child = self.repo / 'derive'
        child.mkdir()
        (child / 'Cargo.toml').write_text(
            '[package]\nname = "derive"\nversion = "0.1.0"\nedition = "2021"\n')
        target = child / 'src/lib.rs'
        target.parent.mkdir()
        target.write_text('pub fn derive() {}\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        command_log = self.repo.parent / f'child-commands-{self.repo.name}.txt'
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text(f'#!/bin/sh\nprintf "%s:%s\\n" "{name}" "$PWD" >> "{command_log}"\n')
            script.chmod(0o755)
        fake_bin = self.repo.parent / f'child-bin-{self.repo.name}'
        fake_bin.mkdir()
        cargo = fake_bin / 'cargo'
        cargo.write_text(f'#!/bin/sh\nprintf "cargo:%s\\n" "$*" >> "{command_log}"\n')
        cargo.chmod(0o755)
        env = dict(os.environ, PATH=f'{fake_bin}:{os.environ["PATH"]}')
        manifest = runner.cargo_manifest(self.repo, target)
        self.assertEqual(manifest, 'derive/Cargo.toml')
        runtime = self.repo.parent / f'child-runtime-{self.repo.name}'
        runner.capture_baseline_style_diagnostics(self.repo, manifest, runtime, env)
        runner.align_worker(1, self.repo, runtime / 'logs/worker-1', manifest, env=env)
        report = runner.run_project_validation(self.repo, runtime, env, set(), manifest=manifest)
        self.assertTrue(report['ok'])
        lines = command_log.read_text().splitlines()
        self.assertEqual(lines[:2], [f'style-check.sh:{self.repo}', f'align-ci.sh:{self.repo}'])
        self.assertEqual(lines[2:4], [f'align-ci.sh:{self.repo}', f'style-check.sh:{self.repo}'])
        self.assertTrue(any('--manifest-path derive/Cargo.toml' in line for line in lines[4:]))

    def test_dry_run_reports_initial_groups_without_running_codex(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = runner.main(['--dry-run', '--repo', str(self.repo), '--parallel', '2'])
        self.assertEqual(code, 0)
        self.assertIn('待审文件：3', output.getvalue())

    def test_multiple_relative_files_are_deduplicated_and_only_they_are_selected(self):
        previous = Path.cwd()
        output = io.StringIO()
        try:
            os.chdir(self.repo)
            with redirect_stdout(output):
                code = runner.main(['--dry-run', 'src/a.rs', 'src/sub/b.rs', 'src/sub/b.rs'])
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0)
        self.assertIn('待审文件：2', output.getvalue())
        self.assertIn('src/a.rs', output.getvalue())
        self.assertIn('src/sub/b.rs', output.getvalue())
        self.assertNotIn('other.rs', output.getvalue())

    def test_multiple_files_reject_untracked_rust_file_before_worktree_creation(self):
        untracked = self.repo / 'src/new.rs'
        untracked.write_text('pub fn new() {}\n')
        with patch.object(runner, 'create_worktrees', side_effect=AssertionError('unexpected')):
            with self.assertRaisesRegex(RuntimeError, '不在 HEAD 基线中'):
                runner.main(['--dry-run', str(self.repo / 'src/a.rs'), str(untracked)])

    def test_multiple_paths_reject_directory_mixed_with_files(self):
        with self.assertRaisesRegex(RuntimeError, '必须都是 Rust 文件路径'):
            runner.main(['--dry-run', str(self.repo / 'src/a.rs'), str(self.repo / 'src')])

    @patch.object(runner, 'preflight_run', new=lambda *args: None)
    def test_duplicate_file_paths_keep_single_file_direct_mode(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        source = str(self.repo / 'src/a.rs')
        with patch.object(runner.shutil, 'which', return_value='/usr/bin/codex'), \
             patch.object(runner, 'create_worktrees', side_effect=AssertionError('unexpected')), \
             patch.object(runner, 'run_single_file') as direct:
            self.assertEqual(runner.main([source, source]), 0)
        direct.assert_called_once()
        self.assertEqual(direct.call_args.args[1], 'src/a.rs')

    @patch.object(runner, 'preflight_run', new=lambda *args: None)
    @patch.object(runner, 'preflight_validation', new=lambda *args, **kwargs: None)
    def test_single_file_reviews_in_place_without_worktrees(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'add manifest')
        (self.repo / 'src/a.rs').write_text('pub fn a() { /* existing edit */ }\n')
        (self.repo / 'unrelated.txt').write_text('keep this change\n')
        reviewed = []

        def fake_review(tree, path, schema, log_dir, mode, **kwargs):
            reviewed.append((tree, path, mode))
            (tree / path).write_text('pub fn a() { /* reviewed edit */ }\n')
            return {'result': {'changed_paths': [{'path': path, 'change': 'MODIFIED',
                                                 'reason': 'reviewed'}]},
                    'changes': {path: {'change': 'MODIFIED'}}}, log_dir / 'session-0001.log'

        with patch.object(runner.shutil, 'which', return_value='/usr/bin/codex'), \
             patch.object(runner, 'create_worktrees', side_effect=AssertionError('unexpected worktree')), \
             patch.object(runner, 'review_file', side_effect=fake_review):
            self.assertEqual(runner.main([str(self.repo / 'src/a.rs')]), 0)

        self.assertEqual(reviewed, [(self.repo, 'src/a.rs', 'fix')])
        self.assertEqual((self.repo / 'src/a.rs').read_text(), 'pub fn a() { /* reviewed edit */ }\n')
        self.assertEqual((self.repo / 'unrelated.txt').read_text(), 'keep this change\n')
        self.assertFalse((self.repo / runner.INSTALL).exists())
        self.assertEqual(git(self.repo, 'worktree', 'list', '--porcelain').count(b'worktree '), 1)

    @patch.object(runner, 'preflight_run', new=lambda *args: None)
    @patch.object(runner, 'preflight_validation', new=lambda *args, **kwargs: None)
    def test_single_file_reviews_new_related_rust_files_sequentially(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'add manifest')
        reviewed = []

        def fake_review(tree, path, schema, log_dir, mode, **kwargs):
            reviewed.append(path)
            if path == 'src/a.rs':
                target = tree / 'src/a/new.rs'
                target.parent.mkdir(parents=True)
                target.write_text('pub fn new() {}\n')
                changes = {'src/a/new.rs': {'change': 'ADDED'}}
            else:
                changes = {}
            return {'result': {}, 'changes': changes}, log_dir / 'session-0001.log'

        with patch.object(runner.shutil, 'which', return_value='/usr/bin/codex'), \
             patch.object(runner, 'review_file', side_effect=fake_review):
            self.assertEqual(runner.main([str(self.repo / 'src/a.rs')]), 0)
        self.assertEqual(reviewed, ['src/a.rs', 'src/a/new.rs'])

    @patch.object(runner, 'preflight_run', new=lambda *args: None)
    @patch.object(runner, 'preflight_validation', new=lambda *args, **kwargs: None)
    def test_single_file_can_review_untracked_rust_file_in_place(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'add manifest')
        (self.repo / 'src/new.rs').write_text('pub fn new() {}\n')
        reviewed = []

        def fake_review(tree, path, schema, log_dir, mode, **kwargs):
            reviewed.append(path)
            return {'result': {}, 'changes': {}}, log_dir / 'session-0001.log'

        with patch.object(runner.shutil, 'which', return_value='/usr/bin/codex'), \
             patch.object(runner, 'review_file', side_effect=fake_review):
            self.assertEqual(runner.main([str(self.repo / 'src/new.rs')]), 0)
        self.assertEqual(reviewed, ['src/new.rs'])
        self.assertEqual((self.repo / 'src/new.rs').read_text(), 'pub fn new() {}\n')

    @patch.object(runner, 'preflight_run', new=lambda *args: None)
    def test_single_file_rejects_unreported_changes_and_removes_temporary_inputs(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        git(self.repo, 'add', 'Cargo.toml')
        git(self.repo, 'commit', '-qm', 'add manifest')

        def fake_review(tree, path, schema, log_dir, mode, **kwargs):
            (tree / 'other.rs').write_text('pub fn changed() {}\n')
            return {'result': {}, 'changes': {}}, log_dir / 'session-0001.log'

        with patch.object(runner.shutil, 'which', return_value='/usr/bin/codex'), \
             patch.object(runner, 'review_file', side_effect=fake_review):
            with self.assertRaisesRegex(RuntimeError, '超出已核准范围'):
                runner.main([str(self.repo / 'src/a.rs')])
        self.assertFalse((self.repo / runner.INSTALL).exists())

    def test_review_queue_merge_validation_and_writeback_pipeline(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "review-fixture"\nversion = "0.1.0"\nedition = "2021"\n')
        infra = self.repo / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text('#!/bin/sh\nexit 0\n')
            script.chmod(0o755)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'validation fixture')
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        integration = self.repo.parent / f'e2e-integration-{self.repo.name}'
        worker = self.repo.parent / f'e2e-worker-{self.repo.name}'
        for name, target in (('integration', integration), ('worker', worker)):
            subprocess.run(['git', 'clone', '-q', str(self.repo), str(target)], check=True)
            git(target, 'config', 'user.email', 'unit@example.com')
            git(target, 'config', 'user.name', 'Unit Test')
        runtime = self.repo.parent / f'e2e-runtime-{self.repo.name}'
        runtime.mkdir()
        fake_bin = self.repo.parent / f'e2e-bin-{self.repo.name}'
        fake_bin.mkdir()
        cargo = fake_bin / 'cargo'
        cargo.write_text('#!/bin/sh\nexit 0\n')
        cargo.chmod(0o755)
        env = dict(os.environ, PATH=f'{fake_bin}:{os.environ["PATH"]}')
        states = {1: {'tree': str(worker), 'main_file': 'src/a.rs',
                      'reviewed': 0, 'skipped': 0, 'total': 1,
                      'clean_paths': set(), 'modified_paths': set(),
                      'session_changed_paths': ()}}
        rules = review_state.rule_ids()
        real_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == 'codex':
                prompt = kwargs['input'].decode()
                main_file = re.search(r'main_file: (.+)', prompt)[1]
                if main_file == 'src/a.rs':
                    target = worker / 'src/a/new.rs'
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text('pub fn new() {}\n')
                    changed = [{'path': 'src/a/new.rs', 'change': 'ADDED', 'reason': '拆分主模块'}]
                    read_paths = ['src/a.rs', 'src/a/new.rs']
                else:
                    changed = []
                    read_paths = [main_file]
                result = {
                    'main_file': main_file,
                    'rules': [{'id': rule_id,
                               'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                               'evidence': '已检查'} for rule_id in sorted(rules)],
                    'inline_tests': [], 'read_paths': read_paths,
                    'changed_paths': changed, 'unresolved': [], 'validations': []}
                output_path = Path(command[command.index('--output-last-message') + 1])
                output_path.write_text(json.dumps(result), encoding='utf-8')
                return subprocess.CompletedProcess(command, 0)
            if command[0] == 'cargo' or str(command[0]).endswith(('/align-ci.sh', '/style-check.sh')):
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with patch.object(runner.subprocess, 'run', side_effect=fake_run):
            approved = runner.process_worker(1, worker, ['src/a.rs'], self.repo, runtime,
                                             'Cargo.toml', threading.Lock(), None, env,
                                             states, head)
            self.assertEqual(states[1]['reviewed'], 2)
            self.assertEqual(states[1]['total'], 2)
            self.assertEqual(approved, {'src/a/new.rs'})
            from rust_style_review_merge import integrate_workers
            merged = integrate_workers(integration, [worker], head, runtime, [approved])
            self.assertFalse(merged[0]['unresolved'])
            self.assertTrue(runner.run_project_validation(
                integration, runtime, env, approved, manifest='Cargo.toml')['ok'])
            runner.write_back(self.repo, integration, head, runtime, approved)
        self.assertEqual((self.repo / 'src/a/new.rs').read_text(), 'pub fn new() {}\n')
        self.assertTrue((runtime / 'logs/worker-1/session-0001.json').is_file())

    def test_created_worktrees_can_be_removed_without_removing_repo_or_logs(self):
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        runtime = self.repo.parent / (self.repo.name + '-runtime')
        integration, workers = runner.create_worktrees(self.repo, head, 2, runtime)
        self.assertTrue(integration.is_dir())
        self.assertTrue(all(path.is_dir() for path in workers))
        logs = runtime / 'logs'
        logs.mkdir()
        (logs / 'result.json').write_text('{}\n')

        runner.remove_worktrees(self.repo, runtime, [integration, *workers])

        self.assertTrue(self.repo.is_dir())
        self.assertTrue(logs.joinpath('result.json').is_file())
        self.assertFalse(integration.exists())
        self.assertFalse(any(path.exists() for path in workers))
        listed = git(self.repo, 'worktree', 'list', '--porcelain').decode()
        self.assertEqual(listed.count('worktree '), 1)

    def test_worktree_cleanup_rejects_paths_outside_runtime(self):
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        runtime = self.repo.parent / (self.repo.name + '-runtime')
        integration, workers = runner.create_worktrees(self.repo, head, 1, runtime)
        self.addCleanup(lambda: subprocess.run(
            ['git', '-C', str(self.repo), 'worktree', 'remove', '--force', str(integration)],
            capture_output=True))
        with self.assertRaisesRegex(RuntimeError, '运行目录之外'):
            runner.remove_worktrees(self.repo, runtime, [self.repo])
        self.assertTrue(integration.is_dir())
        self.assertTrue(workers[0].is_dir())


if __name__ == '__main__':
    unittest.main()

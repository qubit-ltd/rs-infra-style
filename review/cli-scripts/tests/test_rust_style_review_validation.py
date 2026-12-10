"""Regression coverage for scheduler-owned Rust validation."""

import importlib.util
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import rust_style_review_state as state
import rust_style_review as runner


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.tree = self.root / 'repo'
        self.tree.mkdir()
        (self.tree / 'Cargo.toml').write_text(
            '[package]\nname="example"\nversion="0.1.0"\nedition="2021"\n')
        (self.tree / 'src').mkdir()
        (self.tree / 'src/lib.rs').write_text('pub fn sample() {}\n')
        self.logs = self.root / 'logs'
        spec = importlib.util.spec_from_file_location(
            'validation_under_test', SCRIPTS / 'rust_style_review_validation.py')
        self.validation = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.validation)

    def fake_tool(self, name, body):
        directory = self.root / 'bin'
        directory.mkdir(exist_ok=True)
        path = directory / name
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o755)
        return dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}')

    def test_final_format_checks_destination_and_module_with_manifest_edition(self):
        (self.tree / 'tests/new').mkdir(parents=True)
        for path in ('tests/new/case.rs', 'tests/new/mod.rs'):
            (self.tree / path).write_text('fn sample() {}\n')
        changes = {'tests/old.rs': {'change': 'MOVED_FROM'},
                   'tests/new/case.rs': {'change': 'MOVED_TO'},
                   'tests/new/mod.rs': {'change': 'ADDED'}}
        env = self.fake_tool('rustfmt', 'printf "%s\\n" "$*"\nexit 0\n')
        result = self.validation.validate_final_files(self.tree, changes, self.logs, env)
        self.assertTrue(result['ok'])
        self.assertEqual([item['paths'] for item in result['commands']],
                         [['tests/new/case.rs'], ['tests/new/mod.rs']])
        self.assertTrue(all('2021' in item['command'] for item in result['commands']))
        self.assertTrue(all('--check' in item['command'] for item in result['commands']))
        self.assertNotIn('tests/old.rs', json.dumps(result['commands']))

    def test_final_failure_cannot_be_hidden_by_earlier_success(self):
        env = self.fake_tool('rustfmt', 'printf "Diff in src/lib.rs:1:\\n"\nexit 1\n')
        with self.assertRaisesRegex(RuntimeError, '最终格式检查失败'):
            self.validation.validate_final_files(
                self.tree, {'src/lib.rs': {'change': 'MODIFIED'}}, self.logs, env)
        self.assertFalse(json.loads((self.logs / 'final-validation.json').read_text())['ok'])

    def test_agent_history_is_audit_only_with_scheduler_evidence(self):
        result = {'main_file': 'src/lib.rs',
                  'rules': [{'id': 'VERIFY-001', 'status': 'N/A', 'evidence': '调度器验证'}],
                  'inline_tests': [], 'read_paths': ['src/lib.rs'],
                  'changed_paths': [], 'unresolved': [],
                  'validations': [{'command': 'git diff && rustfmt --check old.rs',
                                   'exit_code': 1, 'evidence': '修正前的历史检查'}]}
        state.validate_review_result(result, 'src/lib.rs', {}, set(), {'VERIFY-001'},
                                     check_validation_history=False)
        with self.assertRaisesRegex(ValueError, '单文件验证失败'):
            state.validate_review_result(result, 'src/lib.rs', {}, set(), {'VERIFY-001'})

    def test_fixture_plan_uses_owning_test_and_does_not_require_compile_success(self):
        fixture = self.tree / 'tests/fixtures/crates/negative'
        fixture.mkdir(parents=True)
        (fixture / 'Cargo.toml').write_text('[package]\nname="negative"\nversion="0.1.0"\n')
        (self.tree / 'tests/owner_tests.rs').write_text(
            '#[test]\nfn expected_failure() { let path = '
            '"tests/fixtures/crates/negative/Cargo.toml"; }\n')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml',
            'tests/fixtures/crates/negative/Cargo.toml'])
        commands = [item['command'] for item in plan]
        self.assertTrue(any(command[1] == 'test' and '--test' in command
                            and 'owner_tests' in command for command in commands))
        self.assertFalse(any(command[1] == 'check' and
                             'tests/fixtures/crates/negative/Cargo.toml' in command
                             for command in commands))

    def test_unowned_documentation_crate_is_validated_without_configuration(self):
        manifest = 'tests/fixtures/documentation_examples/Cargo.toml'
        fixture = (self.tree / manifest).parent
        (fixture / 'src').mkdir(parents=True)
        (fixture / 'Cargo.toml').write_text(
            '[package]\nname="documentation-examples"\nversion="0.0.0"\n'
            'edition="2024"\npublish=false\n[workspace]\n')
        (fixture / 'src/lib.rs').write_text('pub fn example() {}\n')
        plan = self.validation.build_validation_plan(self.tree, [manifest])
        self.assertEqual(len(plan), 3)
        self.assertTrue(all(item['manifest'] == manifest for item in plan))
        self.assertTrue(all('--locked' in item['command'] for item in plan))
        self.assertEqual([item['command'][1] for item in plan], ['check', 'check', 'clippy'])
        env = self.fake_tool('cargo', 'exit 0\n')
        report = self.validation.preflight_validation(self.tree, plan, self.logs, env)
        self.assertTrue(report['ok'])
        self.assertFalse((self.tree / '.rust-style-review.json').exists())

    def test_unowned_fixture_compile_failure_is_not_treated_as_expected_failure(self):
        manifest = 'tests/fixtures/negative/Cargo.toml'
        (self.tree / manifest).parent.mkdir(parents=True)
        (self.tree / manifest).write_text('[package]\nname="negative"\nversion="0.1.0"\n')
        plan = self.validation.build_validation_plan(self.tree, [manifest])
        env = self.fake_tool('cargo', 'printf "error[E0308]: mismatched types\\n"\nexit 101\n')
        with self.assertRaisesRegex(RuntimeError, '基线验证阻塞'):
            self.validation.preflight_validation(self.tree, plan, self.logs, env)
        report = json.loads((self.logs / 'validation-results.json').read_text())
        self.assertFalse(report['ok'])
        self.assertTrue(all(item['exit_code'] == 101 for item in report['commands']))

    def test_plan_covers_default_all_features_and_fuzz_independently(self):
        (self.tree / 'fuzz').mkdir()
        (self.tree / 'fuzz/Cargo.toml').write_text('[package]\nname="fuzz"\nversion="0.1.0"\n')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml', 'fuzz/Cargo.toml'])
        root = [item['command'] for item in plan if item['manifest'] == 'Cargo.toml']
        self.assertTrue(any(command[1] == 'check' and '--all-features' not in command
                            for command in root))
        self.assertTrue(any(command[1] == 'check' and '--all-features' in command for command in root))
        self.assertTrue(any(command[1] == 'clippy' and '--all-features' in command
                            and 'warnings' in command for command in root))
        self.assertTrue(any(item['manifest'] == 'fuzz/Cargo.toml' and
                            item['command'][1] == 'check' for item in plan))
        self.assertTrue(all('--locked' in item['command'] for item in plan))

    def test_preflight_collects_all_failures_without_repair_or_unlock(self):
        env = self.fake_tool('cargo', 'printf "error[E0308]: mismatched types\\n"\nexit 101\n')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
        with self.assertRaisesRegex(RuntimeError, '基线验证阻塞'):
            self.validation.preflight_validation(self.tree, plan, self.logs, env)
        report = json.loads((self.logs / 'validation-results.json').read_text())
        self.assertEqual(len(report['commands']), len(plan))
        self.assertTrue(all(item['exit_code'] == 101 for item in report['commands']))
        self.assertFalse(report['ok'])
        self.assertFalse((self.tree / 'Cargo.lock').exists())

    def lint_output(self, code='clippy::collapsible_if'):
        return json.dumps({'reason': 'compiler-message', 'message': {
            'level': 'error', 'message': 'this if statement can be collapsed',
            'code': {'code': code}, 'spans': []}}) + '\nerror: could not compile `example` (lib) due to 1 previous error\n'

    def test_baseline_lints_are_deferred_but_final_validation_remains_strict(self):
        plan = [item for item in self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
                if item['command'][1] == 'clippy']
        output = self.root / 'cargo-output'
        output.write_text(self.lint_output())
        env = self.fake_tool('cargo', f'cat "{output}"\nexit 101\n')
        report = self.validation.preflight_validation(
            self.tree, plan, self.logs, env, allow_baseline_lints=True)
        self.assertTrue(report['ok'])
        self.assertEqual(report['commands'][0]['exit_code'], 101)
        self.assertTrue(report['commands'][0]['deferred_until_final_validation'])
        with self.assertRaisesRegex(RuntimeError, '最终验证阻塞'):
            self.validation.preflight_validation(self.tree, plan, self.logs / 'final', env, phase='最终')

    def test_baseline_lint_exception_never_hides_compilation_or_tool_failures(self):
        plan = [item for item in self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
                if item['command'][1] == 'clippy']
        output = self.root / 'cargo-output'
        env = self.fake_tool('cargo', f'cat "{output}"\nexit 101\n')
        for suffix in (self.lint_output('E0308'), self.lint_output(None),
                       'error: failed to run custom build command for `example`\n',
                       'error: cannot update the lock file because --locked was passed\n'):
            with self.subTest(error=suffix):
                output.write_text(self.lint_output() + suffix)
                with self.assertRaisesRegex(RuntimeError, '基线验证阻塞'):
                    self.validation.preflight_validation(
                        self.tree, plan, self.logs, env, allow_baseline_lints=True)

    def test_failed_lock_preparation_still_blocks_locked_validation(self):
        env = self.fake_tool('cargo',
            'printf "error: cannot update the lock file because --locked was passed\\n"\nexit 101\n')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
        with self.assertRaisesRegex(RuntimeError, '基线验证阻塞'):
            self.validation.preflight_validation(self.tree, plan, self.logs, env)
        report = json.loads((self.logs / 'validation-results.json').read_text())
        self.assertTrue(all(item['failure_kind'] == 'dependency' for item in report['commands']))

    def test_stale_lock_is_prepared_in_copy_and_reused_for_final_validation(self):
        (self.tree / 'Cargo.lock').write_text('stale\n')
        env = self.fake_tool('cargo', '''
case "$*" in
  *metadata*) printf "prepared\\n" > Cargo.lock; exit 0 ;;
esac
if [ "$(cat Cargo.lock)" != prepared ]; then
  echo "error: cannot update the lock file because --locked was passed"
  exit 101
fi
case "$*" in *--locked*) exit 0 ;; *) exit 99 ;; esac
''')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
        baseline = self.validation.preflight_validation(self.tree, plan, self.logs, env)
        final = self.validation.preflight_validation(
            self.tree, plan, self.logs / 'final', env, phase='最终')
        self.assertTrue(baseline['ok'])
        self.assertTrue(final['ok'])
        self.assertEqual((self.tree / 'Cargo.lock').read_text(), 'stale\n')
        snapshots = {item['lockfile_preparation'] for report in (baseline, final)
                     for item in report['commands']}
        self.assertEqual(len(snapshots), 1)
        prepared = json.loads(Path(snapshots.pop()).read_text())
        self.assertEqual(prepared['changed_lockfiles'], ['Cargo.lock'])
        self.assertTrue(prepared['ok'])

    def test_prepared_lock_does_not_hide_real_compile_errors(self):
        (self.tree / 'Cargo.lock').write_text('stale\n')
        env = self.fake_tool('cargo', '''
case "$*" in *metadata*) echo prepared > Cargo.lock; exit 0 ;; esac
if [ "$(cat Cargo.lock)" != prepared ]; then
  echo "error: cannot update the lock file because --locked was passed"
else
  echo "error[E0308]: mismatched types"
fi
exit 101
''')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
        with self.assertRaisesRegex(RuntimeError, '基线验证阻塞'):
            self.validation.preflight_validation(self.tree, plan, self.logs, env)
        report = json.loads((self.logs / 'validation-results.json').read_text())
        self.assertTrue(all(item['failure_kind'] == 'source' for item in report['commands']))
        self.assertEqual((self.tree / 'Cargo.lock').read_text(), 'stale\n')

    def test_prepared_validation_still_rejects_child_lock_mutation(self):
        (self.tree / 'Cargo.lock').write_text('stale\n')
        env = self.fake_tool('cargo', '''
case "$*" in *metadata*) echo prepared > Cargo.lock; exit 0 ;; esac
if [ "$(cat Cargo.lock)" != prepared ]; then
  echo "error: cannot update the lock file because --locked was passed"
  exit 101
fi
echo child-mutation > Cargo.lock
exit 0
''')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
        with self.assertRaisesRegex(RuntimeError, '基线验证阻塞'):
            self.validation.preflight_validation(self.tree, plan, self.logs, env)
        report = json.loads((self.logs / 'validation-results.json').read_text())
        self.assertTrue(all('Cargo.lock' in item['dependency_changes']
                            for item in report['commands']))
        self.assertEqual((self.tree / 'Cargo.lock').read_text(), 'stale\n')

    def test_worker_and_project_validation_share_prepared_locks(self):
        (self.tree / 'Cargo.lock').write_text('stale\n')
        env = self.fake_tool('cargo', '''
case "$*" in *metadata*) echo prepared > Cargo.lock; exit 0 ;; esac
if [ "$(cat Cargo.lock)" != prepared ]; then
  echo "error: cannot update the lock file because --locked was passed"
  exit 101
fi
exit 0
''')
        infra = self.tree / '.infra/bin'
        infra.mkdir(parents=True)
        for name in ('align-ci.sh', 'style-check.sh'):
            script = infra / name
            script.write_text('#!/bin/sh\nexit 0\n')
            script.chmod(0o755)
        snapshot = {'paths': {}, 'head': 'fixture', 'staged': '', 'tree': str(self.tree)}
        with patch.object(state, 'capture_state', return_value=snapshot):
            runner.cargo_check(self.tree, 'Cargo.toml', self.logs / 'worker-1',
                               self.root, env, 'worker-1')
            report = runner.run_project_validation(self.tree, self.root, env, set(),
                                                    manifest='Cargo.toml')
        self.assertTrue(report['ok'])
        self.assertTrue(all('lockfile_preparation' in item
                            for item in report['commands'] if item['command'][0] == 'cargo'))
        self.assertEqual((self.tree / 'Cargo.lock').read_text(), 'stale\n')

    @unittest.skipUnless(shutil.which('cargo'), '需要 Cargo')
    def test_current_dependency_inputs_override_saved_head_only_in_validation_copy(self):
        source = self.root / 'source'
        shutil.copytree(self.tree, source)
        sibling = self.root / 'dependency'
        (sibling / 'src').mkdir(parents=True)
        (sibling / 'Cargo.toml').write_text(
            '[package]\nname="dependency"\nversion="0.2.0"\nedition="2021"\n')
        (sibling / 'src/lib.rs').write_text('pub fn updated_api() {}\n')
        (source / 'Cargo.toml').write_text((source / 'Cargo.toml').read_text() +
            '[dependencies]\ndependency={version="0.2",path="../dependency"}\n')
        (self.tree / 'src/lib.rs').write_text('pub fn sample() { dependency::updated_api(); }\n')
        original = (self.tree / 'Cargo.toml').read_bytes()
        current = (source / 'Cargo.toml').read_bytes()
        env = dict(os.environ, CARGO_NET_OFFLINE='true',
                   CARGO_TARGET_DIR=str(self.root / 'target'))
        self.validation.configure_dependency_source(source, env)
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])[:1]
        report = self.validation.preflight_validation(self.tree, plan, self.logs, env)
        self.assertTrue(report['ok'])
        self.assertEqual(report['commands'][0]['dependency_source']['repo'], str(source))
        self.assertEqual((self.tree / 'Cargo.toml').read_bytes(), original)
        self.assertEqual((source / 'Cargo.toml').read_bytes(), current)
        self.assertFalse((source / 'Cargo.lock').exists())
        (sibling / 'Cargo.toml').write_text((sibling / 'Cargo.toml').read_text() + '# changed\n')
        with self.assertRaisesRegex(RuntimeError, '本地依赖输入在验证期间发生变化'):
            self.validation.preflight_validation(self.tree, plan, self.logs / 'external-changed', env)
        (sibling / 'Cargo.toml').write_text((sibling / 'Cargo.toml').read_text().replace('# changed\n', ''))
        (source / 'Cargo.toml').write_text(current.decode() + '# changed during run\n')
        with self.assertRaisesRegex(RuntimeError, '依赖输入在验证期间发生变化'):
            self.validation.preflight_validation(self.tree, plan, self.logs / 'changed', env)

    @unittest.skipUnless(shutil.which('cargo'), '需要 Cargo')
    def test_real_cargo_prepares_root_fuzz_member_and_missing_locks(self):
        sibling = self.root / 'sibling'
        (sibling / 'src').mkdir(parents=True)
        (sibling / 'Cargo.toml').write_text(
            '[package]\nname="sibling"\nversion="0.1.0"\nedition="2021"\n')
        (sibling / 'src/lib.rs').write_text('pub fn value() {}\n')
        for case in ('root', 'fuzz', 'member', 'missing'):
            with self.subTest(case=case):
                tree = self.root / case
                crate = tree / case if case in ('fuzz', 'member') else tree
                (crate / 'src').mkdir(parents=True)
                (crate / 'src/lib.rs').write_text('pub fn sample() { sibling::value(); }\n')
                dependency = '../../sibling' if crate != tree else '../sibling'
                (crate / 'Cargo.toml').write_text(
                    '[package]\nname="example"\nversion="0.2.0"\nedition="2021"\n'
                    f'[dependencies]\nsibling={{path="{dependency}"}}\n'
                    + ('[workspace]\n' if case == 'fuzz' else ''))
                if case == 'fuzz':
                    (tree / 'Cargo.toml').write_text('[workspace]\nexclude=["fuzz"]\n')
                elif case == 'member':
                    (tree / 'Cargo.toml').write_text('[workspace]\nmembers=["member"]\n')
                lock = (tree if case == 'member' else crate) / 'Cargo.lock'
                old = 'version=4\n[[package]]\nname="example"\nversion="0.1.0"\n'
                if case != 'missing':
                    lock.write_text(old)
                manifest = (crate / 'Cargo.toml').relative_to(tree).as_posix()
                item = self.validation.build_validation_plan(tree, [manifest])[0]
                env = dict(os.environ, CARGO_NET_OFFLINE='true',
                           CARGO_TARGET_DIR=str(self.root / 'target'))
                report = self.validation.preflight_validation(
                    tree, [item], self.logs / case, env)
                self.assertTrue(report['ok'])
                self.assertIn('lockfile_preparation', report['commands'][0])
                if case == 'missing':
                    self.assertFalse(lock.exists())
                else:
                    self.assertEqual(lock.read_text(), old)

    @unittest.skipUnless(shutil.which('cargo'), '需要 Cargo')
    def test_real_fixture_child_uses_prepared_lock_and_original_locks_stay_unchanged(self):
        fixture = self.tree / 'tests/fixtures/child'
        (fixture / 'src').mkdir(parents=True)
        (fixture / 'Cargo.toml').write_text(
            '[package]\nname="child"\nversion="0.2.0"\nedition="2021"\n[workspace]\n')
        (fixture / 'src/lib.rs').write_text('pub fn sample() {}\n')
        old = 'version=4\n[[package]]\nname="child"\nversion="0.1.0"\n'
        (fixture / 'Cargo.lock').write_text(old)
        (self.tree / 'tests/owner_tests.rs').write_text(
            '#[test]\nfn child() { assert!(std::process::Command::new("cargo")'
            '.args(["check", "--locked", "--manifest-path", '
            '"tests/fixtures/child/Cargo.toml"]).status().unwrap().success()); }\n')
        item = self.validation.build_validation_plan(
            self.tree, ['tests/fixtures/child/Cargo.toml'])[0]
        env = dict(os.environ, CARGO_NET_OFFLINE='true',
                   CARGO_TARGET_DIR=str(self.root / 'target'))
        report = self.validation.preflight_validation(self.tree, [item], self.logs, env)
        self.assertTrue(report['ok'])
        self.assertFalse((self.tree / 'Cargo.lock').exists())
        self.assertEqual((fixture / 'Cargo.lock').read_text(), old)

    def test_dependency_input_rejects_symlinked_configuration_parent(self):
        shared = self.root / 'shared-cargo'
        shared.mkdir()
        (shared / 'config.toml').write_text('[net]\noffline=true\n')
        (self.tree / '.cargo').symlink_to(shared, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, '符号链接'):
            self.validation.dependency_state(self.tree)
        self.assertTrue((shared / 'config.toml').exists())

    def test_dependency_conflict_reports_actual_package_and_manifest(self):
        message = {'reason': 'compiler-message', 'message': {
            'level': 'error', 'message': 'mismatched types',
            'code': {'code': 'E0308', 'explanation': 'long compiler manual'},
            'spans': [{'file_name': 'src/lib.rs', 'line_start': 1, 'column_start': 1,
                       'is_primary': True}],
            'children': [{'level': 'note', 'message':
                'there are multiple different versions of crate `shared_budget` in the dependency graph'}]}}
        output = self.root / 'cargo-output'
        output.write_text(json.dumps(message) + '\n')
        env = self.fake_tool('cargo', f'cat "{output}"\nexit 101\n')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])[:1]
        with self.assertRaisesRegex(RuntimeError, 'Cargo.toml.*shared_budget'):
            self.validation.preflight_validation(self.tree, plan, self.logs, env)
        report = json.loads((self.logs / 'validation-results.json').read_text())
        self.assertIn('shared_budget', report['commands'][0]['causes'][0])
        self.assertNotIn('long compiler manual', str(report['commands'][0]['diagnostics']))

    def test_diagnostic_signature_keeps_error_location_and_ignores_build_noise(self):
        first = 'Checking example v0.1\nerror[E0308]: mismatched types\n --> src/lib.rs:3:1\n'
        second = 'Waiting for lock\nerror[E0308]: mismatched types\n --> src/lib.rs:3:1\n'
        self.assertEqual(self.validation.diagnostic_signature(first, self.tree),
                         self.validation.diagnostic_signature(second, self.tree))
        self.assertNotEqual(self.validation.diagnostic_signature(first, self.tree),
                            self.validation.diagnostic_signature(
                                second.replace('lib.rs', 'other.rs'), self.tree))

    def test_align_stops_after_no_progress_instead_of_repairing_three_times(self):
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        infra = self.tree / '.infra/bin'
        infra.mkdir(parents=True)
        script = infra / 'align-ci.sh'
        script.write_text('#!/bin/sh\nprintf "error[E0308]: mismatched types\\n"\nexit 1\n')
        script.chmod(0o755)
        # capture_state needs an initial HEAD; use a real snapshot supplied at the boundary.
        snapshot = {'paths': {}}
        with patch.object(state, 'capture_state', return_value=snapshot), \
                patch.object(state, 'diff_states', return_value={}), \
                patch.object(runner, 'run_codex',
                             return_value=subprocess.CompletedProcess([], 0)) as repair:
            with self.assertRaisesRegex(RuntimeError, '未修改|无进展'):
                runner.align_worker(1, self.tree, self.logs, 'Cargo.toml')
        self.assertEqual(repair.call_count, 1)

    def test_scheduler_rechecks_format_after_moving_an_entire_test_file(self):
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        subprocess.run(['git', '-C', str(self.tree), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.tree), '-c', 'user.name=Test',
                        '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture'], check=True)
        source = self.tree / 'src/lib.rs'
        result = {'main_file': 'src/lib.rs',
                  'rules': [{'id': rule_id, 'status': 'N/A', 'evidence': '已检查'}
                            for rule_id in sorted(state.rule_ids())],
                  'inline_tests': [], 'read_paths': ['src/lib.rs'],
                  'changed_paths': [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '修正文档'}],
                  'unresolved': [], 'validations': [
                      {'command': 'git diff && rustfmt --check old.rs', 'exit_code': 1,
                       'evidence': '历史失败不决定最终结果'}]}

        def agent(command, log_path, prompt, env):
            self.assertIn('不要修改 Cargo.toml 或 Cargo.lock', prompt)
            source.write_text('/// Sample.\npub fn sample() {}\n')
            Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(result))
            log_path.write_text('completed\n')
            return subprocess.CompletedProcess(command, 0)

        env = self.fake_tool('rustfmt', 'exit 0\n')
        with patch.object(runner, 'run_codex', side_effect=agent):
            runner.review_file(self.tree, 'src/lib.rs', runner.SCHEMA, self.logs, 'fix', env=env)
        report = json.loads((self.logs / 'session-0001.checks/final-validation.json').read_text())
        self.assertTrue(report['ok'])

    def test_preflight_checks_are_identical_to_final_cargo_plan(self):
        command_plan = runner.project_cargo_plan(self.tree)
        self.assertEqual({tuple(item['command']) for item in command_plan},
                         {tuple(item['command']) for item in
                          self.validation.build_validation_plan(self.tree, ['Cargo.toml'])})

    def test_root_package_can_inherit_its_own_workspace_edition(self):
        (self.tree / 'Cargo.toml').write_text(
            '[package]\nname="example"\nversion="0.1.0"\nedition.workspace=true\n'
            '[workspace.package]\nedition="2024"\n')
        command = self.validation.rustfmt_command(self.tree, 'src/lib.rs')
        self.assertEqual(command[command.index('--edition') + 1], '2024')

    def test_explicit_standalone_fixture_is_checked_instead_of_skipped(self):
        fixture = 'tests/fixtures/docs/Cargo.toml'
        (self.tree / fixture).parent.mkdir(parents=True)
        (self.tree / fixture).write_text('[package]\nname="docs"\nversion="0.1.0"\n')
        (self.tree / '.rust-style-review.json').write_text(json.dumps(
            {'fixtures': {fixture: {'kind': 'standalone'}}}))
        commands = self.validation.build_validation_plan(self.tree, [fixture])
        self.assertEqual(len(commands), 3)
        self.assertTrue(all('--locked' in item['command'] for item in commands))

    def test_explicit_fixture_owner_handles_dynamically_built_manifest_paths(self):
        fixture = 'tests/fixtures/negative/Cargo.toml'
        (self.tree / fixture).parent.mkdir(parents=True)
        (self.tree / fixture).write_text('[package]\nname="negative"\nversion="0.1.0"\n')
        (self.tree / '.rust-style-review.json').write_text(json.dumps(
            {'fixtures': {fixture: {'manifest': 'Cargo.toml', 'test': 'owner_tests'}}}))
        commands = self.validation.build_validation_plan(self.tree, [fixture])
        self.assertEqual(len(commands), 1)
        self.assertIn('owner_tests', commands[0]['command'])

    def test_owner_subprocess_cannot_silently_update_dependency_inputs(self):
        lock = self.tree / 'Cargo.lock'
        lock.write_text('original\n')
        env = self.fake_tool('cargo', 'printf "changed\\n" > Cargo.lock\nexit 0\n')
        plan = self.validation.build_validation_plan(self.tree, ['Cargo.toml'])
        with self.assertRaisesRegex(RuntimeError, '基线验证阻塞'):
            self.validation.preflight_validation(self.tree, plan, self.logs, env)
        report = json.loads((self.logs / 'validation-results.json').read_text())
        self.assertFalse(report['ok'])
        self.assertIn('Cargo.lock', report['commands'][0]['dependency_changes'])

    def test_writeback_rechecks_format_even_after_successful_project_report(self):
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        subprocess.run(['git', '-C', str(self.tree), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.tree), '-c', 'user.name=Test',
                        '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture'], check=True)
        head = subprocess.check_output(['git', '-C', str(self.tree), 'rev-parse', 'HEAD']).decode().strip()
        integration = self.root / 'integration'
        subprocess.run(['git', 'clone', '-q', str(self.tree), str(integration)], check=True)
        (integration / 'src/lib.rs').write_text('pub fn sample( ) { }\n')
        env = self.fake_tool('rustfmt', 'exit 1\n')
        with patch.dict(os.environ, env):
            with self.assertRaisesRegex(RuntimeError, '最终格式检查失败'):
                runner.write_back(self.tree, integration, head, self.logs, {'src/lib.rs'})
        self.assertEqual((self.tree / 'src/lib.rs').read_text(), 'pub fn sample() {}\n')

    def test_worker_for_fixture_also_uses_owner_test(self):
        fixture = 'tests/fixtures/negative/Cargo.toml'
        (self.tree / fixture).parent.mkdir(parents=True)
        (self.tree / fixture).write_text('[package]\nname="negative"\nversion="0.1.0"\n')
        (self.tree / 'tests/owner.rs').write_text(f'const PATH: &str = "{fixture}";\n')
        env = self.fake_tool('cargo', '[ "$1" = test ] || exit 101\nexit 0\n')
        with patch.object(state, 'capture_state', return_value={}), \
                patch.object(state, 'diff_states', return_value={}), \
                patch.object(runner, 'run_codex') as repair:
            runner.cargo_check(self.tree, fixture, self.logs, self.root, env, 'worker-1')
        repair.assert_not_called()

    def test_resume_requeues_a_file_with_failed_final_format_evidence(self):
        self.logs.mkdir()
        (self.logs / 'session-0001.log').write_text('completed\n')
        (self.logs / 'session-0001.json').write_text(json.dumps({
            'main_file': 'src/lib.rs', 'changed_paths': [], 'unresolved': [], 'validations': []}))
        checks = self.logs / 'session-0001.checks'
        checks.mkdir()
        (checks / 'final-validation.json').write_text(json.dumps(
            {'version': 2, 'ok': False, 'commands': []}))
        with patch.object(runner, 'git', return_value=b''), \
                patch('rust_style_review_merge.status_paths', return_value=[]):
            pending, approved, reviewed = runner.recover_worker_queue(
                self.tree, ['src/lib.rs'], self.logs)
        self.assertEqual((pending, approved, reviewed), (['src/lib.rs'], set(), 0))


if __name__ == '__main__':
    unittest.main()

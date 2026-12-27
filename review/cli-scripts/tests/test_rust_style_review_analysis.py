"""Contract tests for deterministic analysis subprocesses and result caching."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_analysis as analysis


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.tree = self.root / 'project'
        self.tree.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        (self.tree / 'src').mkdir()
        (self.tree / 'src/lib.rs').write_text('pub fn value() {}\n')
        self.runtime = self.root / 'analysis'
        self.rules = self.root / 'standards'
        self.rules.mkdir()
        (self.rules / 'rust-coding-standard.md').write_text('| DOC-001 | Header | script |\n')
        self.digest = analysis.standard_source.standard.snapshot_digest(self.rules)
        self.binary = self.root / 'analyzer'
        self.binary.write_text('''#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv
project = pathlib.Path(args[args.index('--project') + 1])
paths = json.loads(pathlib.Path(args[args.index('--files-from') + 1]).read_text())
report = json.loads(pathlib.Path(__file__).with_suffix('.json').read_text())
report['files'] = paths
print(json.dumps(report))
sys.exit(report.pop('_exit', 0))
''')
        self.binary.chmod(0o755)
        self.payload = {
            'schema_version': 1, 'analyzer_version': '0.1.0',
            'standards_digest': self.digest, 'supported_standards_digest': self.digest,
            'input_digest': 'a' * 64, 'diagnostics': [],
            'coverage': [{'path': 'src/lib.rs', 'rule_id': 'DOC-001', 'check_id': 'header',
                          'status': 'pass', 'evidence': 'accepted template'}],
            'blocked': [], 'context_files': [], 'excluded': [], 'files': ['src/lib.rs'],
        }
        self.binary.with_suffix('.json').write_text(json.dumps(self.payload))
        self.env = dict(os.environ, RUST_STYLE_ANALYZER=str(self.binary))
        self.launcher = self.make_launcher()
        self.patch = patch.object(analysis.standard_source, 'RULES', self.rules / 'rust-coding-standard.md')
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_moved_exception_uses_snapshot_and_preserves_original_configuration(self):
        old = self.tree / 'src/old.rs'
        old.write_text('fn distinctive() {}\n')
        subprocess.run(['git', '-C', str(self.tree), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.tree), '-c', 'user.name=Test',
                        '-c', 'user.email=test@example.com', 'commit', '-qm', 'baseline'], check=True)
        old.rename(self.tree / 'src/new.rs')
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format = 1\n[[exceptions]]\nrule = "coverage-cfg"\npath = "src/old.rs"\nreason = "existing policy"\n')
        original = config.read_bytes()
        script = self.binary.read_text().replace('import json, pathlib, sys', 'import json, pathlib, sys, hashlib')
        script = script.replace("report['files'] = paths", "report['files'] = paths\nconfig = project / '.infra/style/exceptions.toml'\nassert 'src/new.rs' in config.read_text()\nreport['context_files'] = [{'path': '.infra/style/exceptions.toml', 'digest': hashlib.sha256(config.read_bytes()).hexdigest()}]")
        self.binary.write_text(script)
        report = self.run_analysis()
        self.assertEqual(report['exception_path_aliases'], {'src/old.rs': 'src/new.rs'})
        self.assertTrue(Path(report['exception_config_patch']).is_file())
        self.assertEqual(config.read_bytes(), original)
        self.assertTrue(self.run_analysis()['cached'])

    def test_contradictory_legacy_test_naming_is_rejected_before_review(self):
        diagnostic = self.diagnostic()
        diagnostic.update(rule_id='TEST-003', check_id='test-file-name', path='src/async_progress/tests.rs')
        with self.assertRaisesRegex(analysis.AnalysisError, '规则适用范围冲突'):
            getattr(analysis, 'validate_role_contract', lambda report: None)({'diagnostics': [diagnostic]})

    def test_exception_snapshot_keeps_invalid_copyright_config_blocked(self):
        config = self.tree / '.infra/style/copyright.toml'
        config.parent.mkdir(parents=True)
        (config.parent / 'exceptions.toml').write_text('format = 1\n')
        config.symlink_to(self.root / 'outside-policy.toml')
        script = self.binary.read_text().replace("report['files'] = paths", """report['files'] = paths
config = project / '.infra/style/copyright.toml'
if config.is_symlink() or config.is_dir():
    report['blocked'] = [{'path': '', 'reason': 'copyright.toml must be a regular file'}]
    report['coverage'][0]['status'] = 'blocked'
    report['_exit'] = 2""")
        self.binary.write_text(script)
        overlay = {'original': b'', 'effective': b'format = 1\n', 'effective_digest': 'a' * 64,
                   'path': '.infra/style/exceptions.toml', 'aliases': {'src/old.rs': 'src/lib.rs'}}
        with patch('rust_style_review_paths.exception_overlay', return_value=overlay):
            report = self.run_analysis()
        self.assertEqual(report['exit_code'], 2)
        self.assertIn('copyright.toml', report['blocked'][0]['reason'])

    def test_contradictory_fixture_documentation_is_rejected_before_review(self):
        diagnostic = self.diagnostic()
        diagnostic.update(rule_id='DOC-002', check_id='rustdoc-presence', path='tests/support/fixture/main.rs')
        with self.assertRaisesRegex(analysis.AnalysisError, '规则适用范围冲突'):
            getattr(analysis, 'validate_role_contract', lambda report: None)({'diagnostics': [diagnostic]})

    def test_legacy_production_docs_reject_all_known_harness_trees(self):
        for path in ('tests/harness/main.rs', 'src/tests/harness/main.rs',
                     'benches/harness/main.rs', 'examples/harness/main.rs', 'fuzz/target.rs'):
            diagnostic = dict(self.diagnostic(), rule_id='DOC-002', check_id='rustdoc-presence', path=path)
            with self.subTest(path=path), self.assertRaisesRegex(analysis.AnalysisError, '规则适用范围冲突'):
                analysis.validate_role_contract({'diagnostics': [diagnostic]})

    def test_in_scope_diagnostics_are_not_filtered_or_rewritten(self):
        report = {'diagnostics': [dict(self.diagnostic(), rule_id='TEST-003',
            check_id='test-file-name', path='tests/parser.rs'), dict(self.diagnostic(),
            rule_id='DOC-002', check_id='rustdoc-presence', path='src/lib.rs')]}
        before = json.dumps(report)
        getattr(analysis, 'validate_role_contract', lambda report: None)(report)
        self.assertEqual(json.dumps(report), before)

    def make_launcher(self, project=None):
        project = project or self.tree
        launcher = project / '.infra/bin/style-analyze.sh'
        helper = project / '.infra/lib/style_analyze.py'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text('# managed analyzer helper\n')
        launcher.write_text("""#!/usr/bin/env python3
import hashlib, json, os, pathlib, subprocess, sys
installation = pathlib.Path(__file__).resolve().parents[2]
binary = pathlib.Path(os.environ.get('RUST_STYLE_ANALYZER', str(installation / '.infra/style/bin/rs-infra-style')))
if '--describe-analyzer' in sys.argv:
    if not binary.is_file():
        print('Analyzer executable missing', file=sys.stderr)
        sys.exit(2)
    print(json.dumps({'schema_version': 1, 'executable': str(binary.resolve()),
                      'sha256': hashlib.sha256(binary.read_bytes()).hexdigest(), 'revision': None}))
else:
    sys.exit(subprocess.call([str(binary), 'analyze', *sys.argv[1:]]))
""")
        launcher.chmod(0o755)
        return launcher

    def test_missing_launcher_runs_original_project_updater_once(self):
        self.launcher.unlink()
        updater = self.tree / 'update-infra.sh'
        updater.write_text('#!/bin/sh\nexit 0\n')
        updater.chmod(0o755)
        real_run = subprocess.run
        calls = []
        def update(command, **kwargs):
            if command == [str(updater)]:
                calls.append(command)
                self.make_launcher()
                return subprocess.CompletedProcess(command, 0, b'updated', b'')
            return real_run(command, **kwargs)
        with patch.object(analysis.subprocess, 'run', side_effect=update):
            env = analysis.prepare_project(self.tree, self.runtime, env=self.env)
            analysis.prepare_project(self.tree, self.runtime, env=env)
        self.assertEqual(len(calls), 1)
        self.assertEqual(env['RUST_STYLE_ANALYZE_SCRIPT'], str(self.launcher))
        self.assertTrue((self.runtime / 'preflight/analyzer-update.stdout.log').is_file())

    def test_missing_updater_is_an_error_even_with_native_override(self):
        self.launcher.unlink()
        with self.assertRaisesRegex(analysis.AnalysisError, 'update-infra.sh'):
            analysis.prepare_project(self.tree, self.runtime, env=self.env)

    def test_failed_or_incomplete_update_does_not_fall_back_to_native(self):
        self.launcher.unlink()
        updater = self.tree / 'update-infra.sh'
        updater.write_text('#!/bin/sh\nprintf "failed update" >&2\nexit 9\n')
        updater.chmod(0o755)
        with self.assertRaisesRegex(analysis.AnalysisError, '9'):
            analysis.prepare_project(self.tree, self.runtime, env=self.env)
        self.assertIn('failed update', (self.runtime / 'preflight/analyzer-update.stderr.log').read_text())
        updater.write_text('#!/bin/sh\nexit 0\n')
        with self.assertRaisesRegex(analysis.AnalysisError, '仍缺少'):
            analysis.prepare_project(self.tree, self.runtime, env=self.env)

    def test_original_launcher_analyzes_worker_without_ignored_installation(self):
        worker = self.root / 'worker'
        worker.mkdir()
        subprocess.run(['git', 'init', '-q', str(worker)], check=True)
        (worker / 'src').mkdir()
        (worker / 'src/lib.rs').write_text('pub fn value() {}\n')
        env = analysis.prepare_project(self.tree, self.runtime, env=self.env)
        with patch.object(analysis.subprocess, 'run', wraps=subprocess.run) as run:
            report = analysis.analyze(worker, ['src/lib.rs'], self.runtime / 'worker', env=env)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(report['exit_code'], 0)
        self.assertTrue(any(command[0] == str(self.launcher) and '--files-from' in command
                            and command[command.index('--project') + 1] == str(worker)
                            for command in commands))
        self.assertFalse((worker / '.infra/style/bin').exists())

    def test_launcher_and_helper_updates_invalidate_cache(self):
        self.run_analysis()
        with self.launcher.open('a') as output:
            output.write('\n# launcher revision\n')
        self.assertFalse(self.run_analysis()['cached'])
        with (self.tree / '.infra/lib/style_analyze.py').open('a') as output:
            output.write('# helper revision\n')
        self.assertFalse(self.run_analysis()['cached'])

    def test_preparation_normalizes_relative_native_override_for_workers(self):
        self.env['RUST_STYLE_ANALYZER'] = '../analyzer'
        env = analysis.prepare_project(self.tree, self.runtime, env=self.env)
        self.assertEqual(env['RUST_STYLE_ANALYZER'], str(self.binary))

    def test_malformed_or_forged_installation_description_is_rejected(self):
        for description in ({'schema_version': 99},
                            {'schema_version': 1, 'executable': str(self.binary),
                             'sha256': 'f' * 64, 'revision': None}):
            with self.subTest(description=description):
                self.launcher.write_text('#!/usr/bin/env python3\nimport json\nprint(' + repr(json.dumps(description)) + ')\n')
                with self.assertRaises(analysis.AnalysisError):
                    self.run_analysis()

    def test_project_launcher_removal_does_not_use_a_path_or_native_fallback(self):
        self.launcher.unlink()
        with self.assertRaisesRegex(analysis.AnalysisError, 'style-analyze.sh'):
            self.run_analysis()

    def test_interrupted_updater_retains_streamed_output(self):
        self.launcher.unlink()
        updater = self.tree / 'update-infra.sh'
        updater.write_text('#!/bin/sh\nexit 0\n')
        updater.chmod(0o755)
        def interrupted(command, **kwargs):
            kwargs['stdout'].write(b'partial installation progress\n')
            kwargs['stderr'].write(b'last tool diagnostic\n')
            raise KeyboardInterrupt
        with patch.object(analysis.subprocess, 'run', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                analysis.prepare_project(self.tree, self.runtime, env=self.env)
        self.assertIn('partial installation progress',
                      (self.runtime / 'preflight/analyzer-update.stdout.log').read_text())
        self.assertIn('last tool diagnostic',
                      (self.runtime / 'preflight/analyzer-update.stderr.log').read_text())

    def test_installation_change_during_analysis_is_not_accepted(self):
        script = self.binary.read_text()
        script = script.replace("report['files'] = paths", "report['files'] = paths\nwith pathlib.Path(__file__).open('a') as changed: changed.write('\\n# concurrent replacement\\n')")
        self.binary.write_text(script)
        with self.assertRaisesRegex(analysis.AnalysisError, '输入发生变化'):
            self.run_analysis()

    def run_analysis(self):
        return analysis.analyze(self.tree, ['src/lib.rs'], self.runtime, env=self.env)

    def update(self, **values):
        self.payload.update(values)
        self.binary.with_suffix('.json').write_text(json.dumps(self.payload))
        # An executable replacement is a new analyzer cache identity.
        with self.binary.open('a') as output:
            output.write('\n# revision\n')

    def diagnostic(self):
        return {'rule_id': 'DOC-001', 'check_id': 'header', 'severity': 'error',
                'path': 'src/lib.rs', 'line': 1, 'column': 1, 'message': 'Missing header',
                'evidence': 'No header present', 'help': 'Add the canonical header',
                'related_locations': []}

    def test_clean_report_is_persisted_and_cached_without_semantic_pass_claim(self):
        self.update(coverage=[dict(self.payload['coverage'][0], status='needs_semantic_review')])
        report = self.run_analysis()
        self.assertEqual(report['exit_code'], 0)
        self.assertFalse(report['cached'])
        self.assertTrue(Path(report['report_path']).is_file())
        self.assertEqual(report['coverage'][0]['status'], 'needs_semantic_review')
        with patch.object(analysis.subprocess, 'run', wraps=subprocess.run) as run:
            cached = self.run_analysis()
        self.assertTrue(cached['cached'])
        self.assertFalse(any('--files-from' in item.args[0] for item in run.call_args_list))

    def test_findings_are_mapped_and_prioritized_without_skipping_clean_files(self):
        self.update(diagnostics=[self.diagnostic()], _exit=1,
                    coverage=[dict(self.payload['coverage'][0], status='fail')])
        report = self.run_analysis()
        self.assertEqual(analysis.repair_findings(report, 'src/lib.rs')[0]['id'], 'DOC-001')
        self.assertIn('Missing header', analysis.repair_findings(report, 'src/lib.rs')[0]['evidence'])
        self.assertEqual(analysis.prioritize(['src/clean.rs', 'src/lib.rs'], report),
                         ['src/lib.rs', 'src/clean.rs'])

    def test_source_config_and_environment_changes_invalidate_cache(self):
        self.run_analysis()
        (self.tree / 'src/lib.rs').write_text('pub fn changed() {}\n')
        self.assertFalse(self.run_analysis()['cached'])
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format = 1\n')
        self.assertFalse(self.run_analysis()['cached'])
        self.env['RUST_STYLE_TEST_CONTEXT'] = 'changed'
        self.assertFalse(self.run_analysis()['cached'])

    def test_explicit_ignored_source_is_bound_to_cache(self):
        (self.tree / '.gitignore').write_text('src/\n')
        self.run_analysis()
        (self.tree / 'src/lib.rs').write_text('pub fn changed() {}\n')
        self.assertFalse(self.run_analysis()['cached'])

    def test_invalid_field_types_are_reported_as_analysis_errors(self):
        self.update(coverage=[dict(self.payload['coverage'][0], status=[])])
        with self.assertRaisesRegex(analysis.AnalysisError, '字段类型'):
            self.run_analysis()

    def test_reported_context_changes_invalidate_cache(self):
        context = self.tree / 'ignored/context.rs'
        context.parent.mkdir()
        context.write_text('type Value = u8;\n')
        (self.tree / '.gitignore').write_text('ignored/\n')
        self.update(context_files=[{'path': 'ignored/context.rs',
                                    'digest': hashlib.sha256(context.read_bytes()).hexdigest()}])
        self.run_analysis()
        context.write_text('type Value = u16;\n')
        with self.assertRaisesRegex(analysis.AnalysisError, '上下文摘要'):
            self.run_analysis()

    def test_exit_two_preserves_blocked_report(self):
        self.update(blocked=[{'path': 'src/lib.rs', 'reason': 'Unsupported syntax'}], _exit=2,
                    coverage=[dict(self.payload['coverage'][0], status='blocked')])
        report = self.run_analysis()
        self.assertEqual(report['exit_code'], 2)
        self.assertEqual(report['blocked'][0]['reason'], 'Unsupported syntax')

    def test_standard_mismatch_and_missing_rule_coverage_fail_closed(self):
        self.update(supported_standards_digest='b' * 64)
        with self.assertRaisesRegex(analysis.AnalysisError, '规范摘要'):
            self.run_analysis()
        self.update(supported_standards_digest=self.digest, coverage=[])
        with self.assertRaisesRegex(analysis.AnalysisError, '覆盖'):
            self.run_analysis()

    def test_invalid_exit_or_inconsistent_clean_exit_is_rejected(self):
        self.update(_exit=7)
        with self.assertRaisesRegex(analysis.AnalysisError, '退出码'):
            self.run_analysis()
        self.update(_exit=0, diagnostics=[self.diagnostic()])
        with self.assertRaisesRegex(analysis.AnalysisError, '退出码'):
            self.run_analysis()

    def test_source_context_and_output_path_symlinks_are_rejected(self):
        source = self.tree / 'src/lib.rs'
        source.unlink()
        source.symlink_to(self.rules / 'rust-coding-standard.md')
        with self.assertRaisesRegex(analysis.AnalysisError, '符号链接'):
            self.run_analysis()
        source.unlink()
        source.write_text('pub fn value() {}\n')
        (self.tree / 'context').symlink_to(self.rules, target_is_directory=True)
        self.update(context_files=[{'path': 'context/rust-coding-standard.md',
                                    'digest': hashlib.sha256((self.rules / 'rust-coding-standard.md').read_bytes()).hexdigest()}])
        with self.assertRaisesRegex(analysis.AnalysisError, '符号链接'):
            self.run_analysis()

    def test_unrelated_owned_symlink_is_bound_without_following(self):
        link = self.tree / 'documentation-link'
        link.symlink_to(self.rules, target_is_directory=True)
        self.assertFalse(self.run_analysis()['cached'])
        self.assertTrue(self.run_analysis()['cached'])
        link.unlink()
        link.symlink_to(self.root / 'other-docs', target_is_directory=True)
        self.assertFalse(self.run_analysis()['cached'])

    def test_gitlink_working_directory_is_bound_without_reading_git_metadata(self):
        nested = self.tree / 'nested'
        nested.mkdir()
        (nested / 'src.rs').write_text('pub struct Nested;\n')
        # Model Git's directory entry without fetching or creating a submodule.
        real_run = analysis.subprocess.run
        def gitlink_command(command, **kwargs):
            result = real_run(command, **kwargs)
            if command[:4] == ['git', '-C', str(self.tree), 'ls-files']:
                result.stdout += b'nested\0'
            return result
        with patch.object(analysis.subprocess, 'run', side_effect=gitlink_command):
            self.run_analysis()
            (nested / 'src.rs').write_text('pub struct Changed;\n')
            self.assertFalse(self.run_analysis()['cached'])

    def test_runtime_inside_project_and_unsafe_requested_paths_are_rejected(self):
        with self.assertRaisesRegex(analysis.AnalysisError, '仓库之外'):
            analysis.analyze(self.tree, ['src/lib.rs'], self.tree / 'reports', env=self.env)
        for path in ('../outside.rs', '/tmp/outside.rs', 'src/../lib.rs'):
            with self.subTest(path=path), self.assertRaises(analysis.AnalysisError):
                analysis.analyze(self.tree, [path], self.runtime, env=self.env)

    def test_missing_binary_and_invalid_json_never_become_clean_reports(self):
        self.env['RUST_STYLE_ANALYZER'] = str(self.root / 'missing')
        with self.assertRaisesRegex(analysis.AnalysisError, 'Analyzer|分析器'):
            self.run_analysis()
        self.env['RUST_STYLE_ANALYZER'] = str(self.binary)
        self.binary.write_text('#!/bin/sh\nprintf "not json"\n')
        with self.assertRaisesRegex(analysis.AnalysisError, 'JSON'):
            self.run_analysis()

    def test_analyzer_source_mutation_is_not_accepted(self):
        script = self.binary.read_text()
        script = script.replace("report['files'] = paths", "report['files'] = paths\n(project / paths[0]).write_text('changed by analyzer')")
        self.binary.write_text(script)
        with self.assertRaisesRegex(analysis.AnalysisError, '输入发生变化'):
            self.run_analysis()

    def test_installed_project_binary_is_used_without_build_or_download(self):
        managed = self.tree / '.infra/style/bin/rs-infra-style'
        managed.parent.mkdir(parents=True)
        managed.write_bytes(self.binary.read_bytes())
        managed.chmod(0o755)
        managed.with_suffix('.json').write_bytes(self.binary.with_suffix('.json').read_bytes())
        self.env.pop('RUST_STYLE_ANALYZER')
        with patch.object(analysis.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(self.run_analysis()['exit_code'], 0)
        commands = [item.args[0] for item in run.call_args_list]
        self.assertTrue(any(command[0] == str(self.launcher) and '--files-from' in command for command in commands))
        self.assertFalse(any(command[0] in ('cargo', 'rustup', 'curl') for command in commands))

    def test_forged_diagnostic_and_cached_coverage_paths_are_rejected(self):
        self.update(diagnostics=[dict(self.diagnostic(), path='../outside.rs')], _exit=1)
        with self.assertRaises(analysis.AnalysisError):
            self.run_analysis()


if __name__ == '__main__':
    unittest.main()

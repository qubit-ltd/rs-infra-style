"""Exercise the shell style gate's copyright diagnostics and exit codes."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class StyleCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='rust-style-check-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.scripts = self.root / 'scripts'
        self.scripts.mkdir()
        original = Path(__file__).parent
        self.script = self.scripts / 'style-check.sh'
        shutil.copyfile(original / self.script.name, self.script)
        (self.scripts / 'style').symlink_to((original / 'style').resolve(), target_is_directory=True)
        (self.scripts / 'rust_style_standard.py').write_text('print("/fixture/standard")\n')

        self.project = self.root / 'cargo project'
        self.project.mkdir()
        (self.project / 'Cargo.toml').write_text('[package]\nname = "example"\nversion = "0.1.0"\n')
        source = self.project / 'src'
        source.mkdir()
        (source / 'lib.rs').write_text('//! Example library.\n')

        self.analyzer = self.root / 'fixture analyzer'
        self.write_executable(self.analyzer, '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

Path(os.environ['ANALYZER_ARGS']).write_text(json.dumps(sys.argv[1:]))
print(os.environ['ANALYZER_DIAGNOSTICS'])
if os.environ['ANALYZER_STATUS'] == '2':
    print('invalid copyright configuration', file=sys.stderr)
sys.exit(int(os.environ['ANALYZER_STATUS']))
''')
        self.args_file = self.root / 'analyzer-args.json'

    def install_launcher(self):
        launcher = self.project / '.infra/bin/style-analyze.sh'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        identity = json.dumps({'executable': str(self.analyzer)})
        self.write_executable(launcher, f'''#!/usr/bin/env bash
[ "$#" -eq 1 ] && [ "$1" = --describe-analyzer ] || exit 2
printf '%s\\n' '{identity}'
''')

    @staticmethod
    def write_executable(path, text):
        path.write_text(text)
        path.chmod(0o755)

    def run_gate(self, status=0, diagnostics='[]', *, install_launcher=True, **settings):
        if install_launcher:
            self.install_launcher()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('STYLE_') and key not in {'RUST_STYLE_ANALYZER', 'RUST_STYLE_ANALYZE_SCRIPT'}}
        env.update(ANALYZER_ARGS=str(self.args_file), ANALYZER_STATUS=str(status),
                   ANALYZER_DIAGNOSTICS=diagnostics, **settings)
        return subprocess.run(['bash', str(self.script), str(self.project)], cwd=self.root,
                              env=env, capture_output=True, text=True, timeout=30)

    def test_pass_preserves_workspace_inventory_and_summary(self):
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('FILE\tproduction\tsrc/lib.rs\t0\t\n', result.stdout)
        self.assertTrue(result.stdout.endswith('SUMMARY\tPASS\t.\t0\tRust style checks passed\n'))
        self.assertEqual(json.loads(self.args_file.read_text()), [
            '--project', str(self.project), '--format', 'json', 'copyright', '--check-headers',
            '--standards', '/fixture/standard',
        ])

    def test_standalone_project_accepts_explicit_or_path_analyzer(self):
        (self.root / 'rs-infra-style').symlink_to(self.analyzer)
        path = os.pathsep.join((str(self.root), os.environ.get('PATH', os.defpath)))
        for settings in ({'RUST_STYLE_ANALYZER': str(self.analyzer)}, {'PATH': path}):
            with self.subTest(settings=settings):
                result = self.run_gate(install_launcher=False, **settings)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('SUMMARY\tPASS\t', result.stdout)

    def test_findings_preserve_tsv_and_count_with_explicit_source_roots(self):
        diagnostics = json.dumps([{'code': 'DOC-001', 'path': 'source code/lib.rs', 'line': 2,
                                   'message': 'first line\nsecond line'},
                                  {'code': 'DOC-001', 'path': 'checks/sample.rs', 'line': 1,
                                   'message': 'invalid header'}])
        result = self.run_gate(1, diagnostics, STYLE_SOURCE_DIR='source code', STYLE_TEST_DIR='checks')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('DOC-001\tFAIL\tsource code/lib.rs\t2\tfirst line\\nsecond line\n', result.stdout)
        self.assertIn('DOC-001\tFAIL\tchecks/sample.rs\t1\tinvalid header\n', result.stdout)
        self.assertTrue(result.stdout.endswith('SUMMARY\tFAIL\t.\t0\tRust style checks found 2 issue(s)\n'))
        self.assertEqual(json.loads(self.args_file.read_text()), [
            '--project', str(self.project), '--format', 'json',
            '--source-dir', 'source code', '--test-dir', 'checks', 'copyright', '--check-headers',
            '--standards', '/fixture/standard',
        ])

    def test_operational_failure_and_invalid_evidence_prevent_a_summary(self):
        for status, diagnostics, message in (
            (2, '[]', 'invalid copyright configuration'),
            (0, '{}', 'invalid copyright header diagnostics'),
            (1, '[]', 'invalid copyright header diagnostics'),
        ):
            with self.subTest(status=status, diagnostics=diagnostics):
                result = self.run_gate(status, diagnostics)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn('SUMMARY\t', result.stdout)

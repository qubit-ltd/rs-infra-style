"""CLI outcomes remain explicit after usage statistics on every exit path."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_pipeline as pipeline


class FinalStatusTests(unittest.TestCase):
    def test_plain_resume_grants_one_batch_to_legacy_org_blockers(self):
        org, docs, execution, migrated, done, integrated = (
            f'src/{name}.rs' for name in ('org', 'docs', 'execution', 'migrated', 'done', 'integrated'))
        stalled = '续审未收敛：调用上限'
        worker = {'pending': [org, docs, execution, migrated], 'done': [done],
                  'errors': dict.fromkeys([org, docs, migrated, done], stalled),
                  'findings': {path: [{'id': 'DOC-002' if path == docs else 'ORG-001'}]
                               for path in (org, docs, execution, migrated, done)},
                  'org_repairs': {migrated: {'phase': 'repair'}}}
        worker['errors'][execution] = 'Codex 退出码 1'
        round_worker = {'pending': [integrated], 'errors': {integrated: stalled},
                        'findings': {integrated: [{'id': 'ORG-001'}]}}
        session = {'mode': 'fix', 'phase': 'incomplete', 'repo': '/repo', 'workers': [worker],
                   'task_attempt_limit': 4, 'task_attempts': dict.fromkeys([org, integrated], 4),
                   'repair_coordinator': {'current': {'workers': [round_worker]}}}
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            pipeline.save_session(runtime, session)
            checkpoint = runtime / pipeline.SESSION

            def execute(loaded, *_args, **_kwargs):
                # The grant must survive interruption before a worker is started.
                self.assertEqual(loaded, json.loads(checkpoint.read_text()))
                return 1

            with patch.object(pipeline.standard_source, 'prepare'), \
                 patch.object(pipeline, 'load_session', side_effect=lambda _: json.loads(checkpoint.read_text())), \
                 patch.object(pipeline, 'report_worktrees'), \
                 patch.object(pipeline, 'execute_session', side_effect=execute), \
                 redirect_stdout(io.StringIO()) as output:
                for _ in range(2):
                    self.assertEqual(pipeline.main(['--resume', directory]), 1)
            saved = json.loads(checkpoint.read_text())
        self.assertEqual(saved['task_attempts'], session['task_attempts'])
        self.assertEqual(saved['task_retry_allowance'], {org: 4, integrated: 4})
        self.assertEqual(saved['task_retry_epochs'], {org: 1, integrated: 1})
        self.assertEqual(saved['org_repair_policy'], pipeline.ORG_REPAIR_POLICY)
        history = saved['task_retry_history']
        self.assertEqual([entry['path'] for entry in history], [org, integrated])
        self.assertTrue(all(entry['attempt_limit'] == 8 and entry['reason']
                            and entry['org_repair_policy'] == pipeline.ORG_REPAIR_POLICY
                            for entry in history))
        self.assertEqual(output.getvalue().count('ORG-001 修复策略升级'), 1)

    def test_retry_blocked_requires_resume_and_a_reason_before_loading(self):
        for args in (['--retry-blocked', 'fixed'],
                     ['--resume', '/tmp/not-loaded', '--retry-blocked', '  ']):
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with patch.object(pipeline.standard_source, 'prepare') as prepare:
                    with self.assertRaises(SystemExit) as raised:
                        pipeline.main(args)
                    self.assertEqual(raised.exception.code, 2)
                    prepare.assert_not_called()

    def run_cli(self, *, code=0, error=None, session=None, args=None, usage_error=None):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            if session is not None:
                (runtime / 'session-v3.json').write_text(json.dumps(session))
            output, stderr = io.StringIO(), io.StringIO()
            def main(argv):
                pipeline.ACTIVE_RUNTIME = runtime if session is not None else None
                if error:
                    raise error
                return code
            def usage():
                print('token 总量：59,021')
                if usage_error:
                    raise usage_error
            cli = getattr(pipeline, 'run_cli', None)
            self.assertTrue(callable(cli), 'The real CLI needs a shared outcome wrapper')
            with patch.object(pipeline, 'main', side_effect=main), redirect_stdout(output), redirect_stderr(stderr):
                result = cli(args or [], report_usage=usage)
            return result, output.getvalue(), stderr.getvalue()

    def test_zero_writeback_is_success_and_final_line_follows_tokens(self):
        code, output, _ = self.run_cli(session={'mode': 'fix', 'phase': 'completed',
            'merge_result': {'applied_paths': [], 'conflict_paths': []}})
        self.assertEqual(code, 0)
        self.assertIn('本次新增回写 0 个路径', output)
        self.assertIn('成功', output.splitlines()[-1])
        self.assertIn('退出码 0', output.splitlines()[-1])
        self.assertGreater(output.index('最终结果'), output.index('token 总量'))

    def test_nonzero_session_result_stays_failure_after_tokens(self):
        code, output, _ = self.run_cli(code=1, session={'phase': 'incomplete',
            'workers': [{'pending': ['src/lib.rs'], 'errors': {'src/lib.rs': 'provider_rejection'}}]})
        self.assertEqual(code, 1)
        self.assertIn('失败', output.splitlines()[-1])
        self.assertIn('provider_rejection', output)

    def test_exception_reports_reason_and_preserves_runtime(self):
        code, output, stderr = self.run_cli(error=RuntimeError('analysis unavailable'), session={'phase': 'analysis'})
        self.assertEqual(code, 1)
        self.assertIn('analysis unavailable', output + stderr)
        self.assertIn('失败', output.splitlines()[-1])
        self.assertIn('运行目录', output)

    def test_interrupt_is_distinct_and_keeps_130(self):
        code, output, _ = self.run_cli(error=KeyboardInterrupt())
        self.assertEqual(code, 130)
        self.assertIn('已中断', output.splitlines()[-1])
        self.assertIn('130', output.splitlines()[-1])

    def test_argument_error_keeps_2(self):
        code, output, _ = self.run_cli(error=SystemExit(2))
        self.assertEqual(code, 2)
        self.assertIn('失败', output.splitlines()[-1])
        self.assertIn('参数', output)

    def test_help_and_dry_run_do_not_claim_review_completed(self):
        for args in (['--help'], ['--dry-run']):
            with self.subTest(args=args):
                code, output, _ = self.run_cli(error=SystemExit(0) if '--help' in args else None, args=args)
                self.assertEqual(code, 0)
                self.assertNotIn('审查与合并完成', output)
                self.assertIn('成功', output.splitlines()[-1])

    def test_review_mode_and_skipped_alignment_are_explicit(self):
        _, output, _ = self.run_cli(session={'mode': 'review', 'phase': 'completed'})
        self.assertIn('只读审查', output)
        self.assertNotIn('合并完成', output)
        _, output, _ = self.run_cli(session={'mode': 'fix', 'phase': 'completed', 'checked_alignment_skipped': True})
        self.assertIn('跳过 alignment', output)

    def test_statistics_error_does_not_mask_failure(self):
        code, output, stderr = self.run_cli(code=1, usage_error=OSError('unreadable usage log'))
        self.assertEqual(code, 1)
        self.assertIn('失败', output.splitlines()[-1])
        self.assertIn('unreadable usage log', stderr)

    def test_malformed_summary_metadata_cannot_mask_failure(self):
        code, output, _ = self.run_cli(code=1, session={'workers': None})
        self.assertEqual(code, 1)
        self.assertIn('失败', output.splitlines()[-1])

    def test_real_shell_entry_prints_status_after_statistics(self):
        script = Path(__file__).resolve().parents[1] / 'rust-style-review.sh'
        for arguments, expected, status in [(['--help'], 0, '成功'), (['--parallel', '0'], 2, '失败')]:
            with self.subTest(arguments=arguments):
                result = subprocess.run(['bash', str(script), *arguments], capture_output=True, text=True)
                self.assertEqual(result.returncode, expected)
                self.assertIn('token 总量', result.stdout)
                self.assertIn('最终结果：' + status, result.stdout.splitlines()[-1])
                self.assertIn(f'退出码 {expected}', result.stdout.splitlines()[-1])

    def test_direct_pipeline_entry_uses_the_same_status(self):
        script = Path(__file__).resolve().parents[1] / 'rust_style_review_pipeline.py'
        result = subprocess.run([sys.executable, str(script), '--help'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn('最终结果：成功', result.stdout.splitlines()[-1])

    def test_multiline_error_still_ends_with_one_complete_status_line(self):
        code, output, _ = self.run_cli(error=RuntimeError('first error\nadditional context'))
        self.assertEqual(code, 1)
        self.assertIn('最终结果：失败', output.splitlines()[-1])
        self.assertIn('first error additional context', output.splitlines()[-1])

    def test_scan_only_conflict_and_unresolved_results_keep_their_boundaries(self):
        _, output, _ = self.run_cli(args=['--fix'])
        self.assertIn('未执行语义审查', output)
        for phase, reason in [('conflicts', '合并冲突'), ('partial', '未解决')]:
            with self.subTest(phase=phase):
                code, output, _ = self.run_cli(code=1, session={'phase': phase})
                self.assertEqual(code, 1)
                self.assertIn(reason, output)
                self.assertIn('最终结果：失败', output.splitlines()[-1])

    def test_recorded_stage_failure_supplies_the_final_reason(self):
        code, output, _ = self.run_cli(code=1, session={'phase': 'incomplete',
            'last_failure': {'type': 'AnalysisError', 'reason': 'analyzer unavailable'}})
        self.assertEqual(code, 1)
        self.assertIn('analyzer unavailable', output.splitlines()[-1])

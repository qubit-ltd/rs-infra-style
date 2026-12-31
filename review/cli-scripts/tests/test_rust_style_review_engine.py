import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_engine as engine
import rust_style_review_state as state
import rust_style_review_context as context


class EngineTests(unittest.TestCase):
    def test_shared_editing_policy_reaches_workers_and_installed_skill(self):
        policy = engine.EDITING_POLICY.read_text()
        self.assertIn('禁止临时编写', policy)
        self.assertIn('单个文件', policy)
        self.assertIn('session_id', policy)
        self.assertIn('确认旧进程及其子进程已退出', policy)
        engine.install_inputs(self.tree)
        installed = self.tree / '.codex/skills/qubit-rust-style-file-review/references/source-editing.md'
        self.assertEqual(installed.read_text(), policy)
        main_skill = engine.SKILL.parent.parent / 'reviewing-rust-code-style/SKILL.md'
        self.assertIn('../rust-style-review-file/references/source-editing.md', main_skill.read_text())
        self.assertIn('references/source-editing.md', engine.SKILL.read_text())

        def agent(command, log, prompt, env):
            self.assertIn(policy, prompt)
            return self.agent(self.result())(command, log, prompt, env)

        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)

    def test_shared_editing_policy_reaches_integration_agent_runner(self):
        with patch.object(engine.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            engine.run_codex(['codex', 'exec'], self.root / 'integration.log', 'resolve conflict', None)
        self.assertIn(engine.EDITING_POLICY.read_text(), run.call_args.kwargs['input'].decode())

    def test_recovery_rebases_only_proven_intervening_edits(self):
        logs = self.root / 'logs'
        logs.mkdir()
        before = state.capture_state(self.tree)
        (logs / 'task-0001.before.json').write_text(json.dumps({'main_file': 'src/lib.rs'}))
        (self.tree / 'src/lib.rs').write_text('pub fn task_edit() {}\n')
        (self.tree / 'src/other.rs').write_text('pub fn other() {}\n')
        after = state.capture_state(self.tree)
        changes = state.diff_states(before, after)
        (logs / 'task-0002.accepted.json').write_text(json.dumps({
            'main_file': 'src/other.rs', 'changes': {'src/other.rs': changes['src/other.rs']}}))
        rebased = engine.rebase_intervening_accepted_changes(before, 'src/lib.rs', logs)
        self.assertEqual(set(state.diff_states(rebased, after)), {'src/lib.rs'})
        (self.tree / 'src/other.rs').write_text('pub fn later_unaccepted_edit() {}\n')
        self.assertIn('src/other.rs', state.diff_states(rebased, state.capture_state(self.tree)))

    def test_repository_scope_overrides_skill_and_accepts_manifest_docs_and_deleted_main(self):
        def agent(command, log, prompt, env):
            self.assertIn('用户明确授权覆盖技能默认范围', prompt)
            self.assertNotIn('不修改 manifest', prompt)
            self.assertNotIn('不扩大为其他非 Rust 文件修改', prompt)
            self.assertNotIn('同 crate 内与本次修正直接相关', prompt)
            (self.tree / 'src/lib.rs').unlink()
            (self.tree / 'Cargo.toml').write_text('[workspace]\nmembers=[]\n')
            (self.tree / 'docs').mkdir()
            (self.tree / 'docs/style.md').write_text('Style migration\n')
            result = self.result()
            result['read_paths'].append('Cargo.toml')
            result['changed_paths'] = [
                {'path': path, 'change': action, 'reason': '同步项目结构'}
                for path, action in [('src/lib.rs', 'DELETED'), ('Cargo.toml', 'MODIFIED'),
                                     ('docs/style.md', 'ADDED')]]
            return self.agent(result)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                  run_agent=agent, repository_scope=True)
        self.assertEqual(set(result['changes']), {'src/lib.rs', 'Cargo.toml', 'docs/style.md'})
        self.assertTrue(result['repository_scope'])
        self.assertEqual(len(result['rules']), len(state.rule_ids()))

    def test_cache_is_bound_to_repository_scope_policy(self):
        logs = self.root / 'logs'
        agent = self.agent(self.result())
        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=agent)
        with patch.object(engine, 'run_codex'):
            result = engine.review_one(self.tree, 'src/lib.rs', logs,
                                       run_agent=agent, repository_scope=True)
        self.assertTrue(result['repository_scope'])
        self.assertEqual(len(list(logs.glob('task-*.accepted.json'))), 2)

    def test_repository_scope_correction_preserves_authorization_and_nonrust_baseline(self):
        docs = self.tree / 'notes.md'
        docs.write_text('User original notes\n')
        prompts = []
        def agent(command, log, prompt, env):
            prompts.append(prompt)
            result = self.result()
            if len(prompts) == 1:
                docs.write_text('Updated notes\n')
            else:
                self.assertIn('用户明确授权覆盖技能默认范围', prompt)
                self.assertIn('报告校正', prompt)
                self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
                snapshots = list((self.root / 'logs/source-snapshots').glob('*.bin'))
                self.assertTrue(any(item.read_bytes() == b'User original notes\n' for item in snapshots))
                diffs = list((self.root / 'logs/source-diffs').rglob('*.diff'))
                self.assertTrue(any(b'-User original notes' in item.read_bytes() for item in diffs))
                result['read_paths'].append('notes.md')
                result['changed_paths'] = [{'path': 'notes.md', 'change': 'MODIFIED',
                                            'reason': '同步用户文档'}]
            return self.agent(result)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                   run_agent=agent, repository_scope=True)
        self.assertEqual(len(prompts), 2)
        self.assertEqual(set(result['changes']), {'notes.md'})

    def test_repository_scope_truncation_retry_keeps_policy(self):
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            self.assertIn('用户明确授权覆盖技能默认范围', prompt)
            if len(calls) == 1:
                (self.tree / 'notes.md').write_text('New notes\n')
                log.write_text('Incomplete response returned, reason: max_output_tokens')
                return subprocess.CompletedProcess(command, 1)
            self.assertIn('累计净差异', prompt)
            result = self.result()
            result['read_paths'].append('notes.md')
            result['changed_paths'] = [{'path': 'notes.md', 'change': 'ADDED', 'reason': '记录迁移'}]
            return self.agent(result)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                   run_agent=agent, repository_scope=True)
        self.assertEqual(len(calls), 2)
        self.assertTrue(result['repository_scope'])

    def test_repository_scope_rejects_reported_ignored_write_before_reconciliation(self):
        (self.tree / '.gitignore').write_text('ignored.md\n')
        result = self.result()
        result['changed_paths'] = [{'path': 'ignored.md', 'change': 'ADDED', 'reason': '记录迁移'}]
        with self.assertRaisesRegex(ValueError, '忽略'):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', repository_scope=True,
                run_agent=self.agent(result, edit=lambda: (self.tree / 'ignored.md').write_text('notes')))

    def test_machine_diagnostic_context_targets_symbol_and_preserves_dispute(self):
        (self.tree / 'src/lib.rs').write_text('/// Formats.\nfn fmt(formatter: usize) {}\n')
        diagnostics = [{'path': 'src/lib.rs', 'rule_id': 'DOC-003',
                        'check_id': 'required-documentation-sections', 'severity': 'error',
                        'line': 2, 'column': 4, 'evidence': 'fmt'}]
        logs = self.root / 'logs'
        logs.mkdir()
        (logs / 'task-0001.json').write_text(json.dumps({
            'main_file': 'src/lib.rs', 'rules': [
                {'id': 'DOC-003', 'status': 'PASS', 'evidence': 'new already has Parameters'}]}))
        prompt = engine.diagnostic_context(self.tree, 'src/lib.rs', diagnostics, logs)
        self.assertIn('2: fn fmt(formatter: usize)', prompt)
        self.assertIn('new already has Parameters', prompt)
        self.assertIn('争议', prompt)
        self.assertIn('#[doc(hidden)]', prompt)
        self.assertIn('self::', prompt)
        self.assertIn('私有字段', prompt)
        token = '[required-documentation-sections@src/lib.rs:2:4]'
        self.assertIn(token, prompt)
        result = self.result()
        with self.assertRaisesRegex(ValueError, '逐条回应'):
            engine.validate_diagnostic_responses(result, diagnostics)
        next(r for r in result['rules'] if r['id'] == 'DOC-003')['evidence'] = token + ' 争议：具体规则依据'
        engine.validate_diagnostic_responses(result, diagnostics)

    def test_diagnostic_coordinates_can_follow_an_unambiguous_full_token(self):
        diagnostics = [{'path': 'src/lib.rs', 'rule_id': 'DOC-003',
                        'check_id': 'required-documentation-sections', 'severity': 'error',
                        'line': line, 'column': 4} for line in (2, 8)]
        result = self.result()
        rule = next(r for r in result['rules'] if r['id'] == 'DOC-003')
        rule['evidence'] = '[required-documentation-sections@src/lib.rs:2:4] fmt fixed; `:8:4` entry fixed'
        engine.validate_diagnostic_responses(result, diagnostics)
        rule['evidence'] = ':2:4 fmt fixed; :8:4 entry fixed'
        with self.assertRaises(ValueError):
            engine.validate_diagnostic_responses(result, diagnostics)

    def test_abbreviated_coordinates_follow_their_own_check(self):
        diagnostics = [{'path': 'src/lib.rs', 'rule_id': 'DOC-003', 'severity': 'error',
                        'check_id': check, 'line': line, 'column': 1}
                       for check, line in [('order', 2), ('order', 8), ('sections', 9)]]
        result = self.result()
        rule = next(r for r in result['rules'] if r['id'] == 'DOC-003')
        rule['evidence'] = '[order@src/lib.rs:2:1]、`:8:1` fixed; [sections@src/lib.rs:9:1] fixed'
        engine.validate_diagnostic_responses(result, diagnostics)
        rule['evidence'] = '[sections@src/lib.rs:2:1]、`:8:1` fixed; [order@src/lib.rs:9:1] fixed'
        with self.assertRaises(ValueError):
            engine.validate_diagnostic_responses(result, diagnostics)

    def test_missing_machine_response_is_corrected_without_accepting_blanket_pass(self):
        diagnostic = {'path': 'src/lib.rs', 'rule_id': 'DOC-003', 'severity': 'error',
                      'check_id': 'required-documentation-sections', 'line': 1, 'column': 1,
                      'evidence': 'value'}
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            if len(calls) > 1:
                self.assertIn('未逐条回应', prompt)
                self.assertIn('只读报告校正', prompt)
                next(r for r in result['rules'] if r['id'] == 'DOC-003')['evidence'] = (
                    '[required-documentation-sections@src/lib.rs:1:1] 无法处理：保留争议')
                result['unresolved'] = [{'id': 'DOC-003', 'path': 'src/lib.rs',
                                         'evidence': '机械诊断仍存在，需要核实规则依据'}]
            return self.agent(result)(command, log, prompt, env)
        # A previously accepted blanket PASS cannot bypass new machine evidence.
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                          run_agent=self.agent(self.result()))
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent,
                                  mechanical_report={'diagnostics': [diagnostic]})
        self.assertEqual(len(calls), 2)
        self.assertTrue(result['unresolved'])

    def test_readonly_correction_uses_machine_diagnostics_for_edited_source(self):
        old = {'path': 'src/lib.rs', 'rule_id': 'IMPORT-001', 'severity': 'error',
               'check_id': 'rustfmt-import-order', 'line': 1, 'column': 1}
        current = {**old, 'check_id': 'import-groups', 'line': 2}
        calls = []

        def refresh(changed):
            self.assertIn('src/lib.rs', changed)
            self.assertIn('use super::Item;', (self.tree / 'src/lib.rs').read_text())
            return {'diagnostics': [current]}

        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            if len(calls) == 1:
                self.assertIn(engine.diagnostic_token(old), prompt)
                def edit():
                    (self.tree / 'src/lib.rs').write_text('mod nested {\nuse super::Item;\n}\n')
                return self.agent(result, edit)(command, log, prompt, env)
            self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
            self.assertNotIn(engine.diagnostic_token(old), prompt)
            self.assertIn(engine.diagnostic_token(current), prompt)
            result['changed_paths'] = [
                {'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '修正导入排序'}]
            rule = next(r for r in result['rules'] if r['id'] == 'IMPORT-001')
            rule.update(status='FAIL', evidence=engine.diagnostic_token(current) + ' 分组仍待修复')
            return self.agent(result)(command, log, prompt, env)

        accepted = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                     run_agent=agent, mechanical_report={'diagnostics': [old]},
                                     refresh_mechanical=refresh)
        self.assertEqual(len(calls), 2)
        self.assertEqual([item['id'] for item in accepted['findings']], ['IMPORT-001'])

    def test_machine_evidence_is_context_not_semantic_pass(self):
        def agent(command, log, prompt, env):
            self.assertIn('确定性分析结果', prompt)
            self.assertIn('不表示整条规则通过', prompt)
            self.assertIn('header-template', prompt)
            return self.agent(self.result())(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
            run_agent=agent, mode='review', mechanical_report={
                'report_path': '/outside/report.json',
                'diagnostics': [{'path': 'src/lib.rs', 'check_id': 'header-template'}],
                'coverage': [{'path': 'src/lib.rs', 'rule_id': 'DOC-001', 'status': 'pass'}]})
        self.assertEqual(result['changes'], {})

    def test_copyright_diagnostic_targets_the_file_header_and_preserves_help(self):
        header = '// Copyright {{header.years}} Example Authors\n// SPDX-License-Identifier: MIT'
        help_text = 'Resolve remaining year placeholders when writing the header.\n' + header
        diagnostic = {'path': 'src/lib.rs', 'check_id': 'header-template', 'rule_id': 'DOC-001',
                      'severity': 'error', 'line': 1, 'column': 1,
                      'message': 'Header differs', 'evidence': 'template mit',
                      'help': help_text, 'related_locations': []}

        def agent(command, log, prompt, env):
            self.assertIn('用该文件的 help 中建议的注释块修正文件头', prompt)
            self.assertIn('按 help 说明填充剩余年份占位符', prompt)
            self.assertIn(json.dumps(help_text, ensure_ascii=False), prompt)
            result = self.result()
            rule = next(item for item in result['rules'] if item['id'] == 'DOC-001')
            rule.update(status='FAIL', evidence=engine.diagnostic_token(diagnostic) + ' 文件头不匹配')
            return self.agent(result)(command, log, prompt, env)

        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent,
                          mode='review', mechanical_report={'diagnostics': [diagnostic]})

    def test_new_or_changed_copyright_config_invalidates_accepted_review(self):
        logs = self.root / 'logs'
        config = self.tree / '.infra/style/copyright.toml'
        calls = []

        def agent(command, log, prompt, env):
            calls.append(prompt)
            return self.agent(self.result())(command, log, prompt, env)

        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=agent)
        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=agent)
        self.assertEqual(len(calls), 1)
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('format = 1\nowner = "Example Authors"\nminimum_year = 2020\nlicense = "MIT"\n')
        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=agent)
        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=agent)
        self.assertEqual(len(calls), 2)
        config.write_text('format = 1\nowner = "Example Authors"\nminimum_year = 2020\nlicense = "Apache-2.0"\n')
        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=agent)
        self.assertEqual(len(calls), 3)

    def test_external_trait_contract_is_readonly_context_not_project_style_debt(self):
        def agent(command, log, prompt, env):
            self.assertIn('第三方 trait 声明是只读上下文', prompt)
            self.assertIn('不能把第三方声明本身的属性缺失当作当前 crate 的违规', prompt)
            return self.agent(self.result())(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent,
            repair_findings=[{'id': 'ATTR-001', 'path': 'src/lib.rs', 'evidence': '外部 IntoResponse 声明没有 must_use'}])
        self.assertEqual(result['changes'], {})

    def test_rule_schema_and_validation_bind_installed_standard_snapshot(self):
        expected = state.rule_ids()
        replacement = self.root / 'new-standard.md'
        replacement.write_text('| NEW-999 | Changed upstream rule |\n')
        def agent(command, log, prompt, env):
            schema = json.loads(Path(command[command.index('--output-schema') + 1]).read_text())
            rules = schema['properties']['rules']
            self.assertIn('enum', rules['items']['properties']['id'])
            self.assertEqual(set(rules['items']['properties']['id']['enum']), expected)
            self.assertEqual(rules['minItems'], len(expected))
            self.assertEqual(rules['maxItems'], len(expected))
            changed = patch.object(engine, 'RULES', replacement)
            changed.start()
            self.addCleanup(changed.stop)
            return self.agent(self.result())(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(result['findings'], [])

    def test_resume_exposes_uncommitted_task_baseline_and_real_diff(self):
        import hashlib
        logs = self.root / 'logs'
        original = '/// Uncommitted baseline.\npub fn value() {}\n'
        (self.tree / 'src/lib.rs').write_text(original)
        def interrupted(command, log, prompt, env):
            (self.tree / 'src/lib.rs').write_text('/// Revised baseline.\npub fn value() {}\n')
            log.write_text('interrupted')
            return subprocess.CompletedProcess(command, 1)
        with self.assertRaises(RuntimeError):
            engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=interrupted)
        def resumed(command, log, prompt, env):
            baseline = logs / 'source-snapshots' / (hashlib.sha256(original.encode()).hexdigest() + '.bin')
            self.assertTrue(baseline.is_file(), '恢复任务必须保留真实的起始源码')
            self.assertEqual(baseline.read_text(), original)
            diffs = list((logs / 'source-diffs').rglob('*.diff'))
            self.assertEqual(len(diffs), 1)
            self.assertIn(str(diffs[0]), prompt)
            self.assertIn('-/// Uncommitted baseline.', diffs[0].read_text())
            self.assertIn('+/// Revised baseline.', diffs[0].read_text())
            result = self.result()
            result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '澄清原有文档'}]
            return self.agent(result)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=resumed)
        self.assertEqual(set(result['changes']), {'src/lib.rs'})

    def test_dependency_context_includes_exact_locked_transitive_reexport(self):
        cargo = self.root / 'cargo'
        registry = cargo / 'registry/src/local'
        for name, version, dependency in [('outer', '1.0.0', '[dependencies]\ninner="0.5"\n[dev-dependencies]\nunused="1"\n'),
                                           ('inner', '0.5.1', ''), ('inner', '0.6.0', ''), ('unused', '1.0.0', '')]:
            root = registry / f'{name}-{version}'
            (root / 'src').mkdir(parents=True)
            (root / 'Cargo.toml').write_text(f'[package]\nname="{name}"\nversion="{version}"\n' + dependency)
            (root / 'src/lib.rs').write_text('pub use inner::Response;\n' if name == 'outer' else 'pub struct Response;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nouter="1"\n')
        (self.tree / 'Cargo.lock').write_text('version=4\n[[package]]\nname="example"\nversion="0.1.0"\n'
            'dependencies=["outer"]\n[[package]]\nname="outer"\nversion="1.0.0"\n'
            'dependencies=["inner 0.5.1"]\n[[package]]\nname="inner"\nversion="0.5.1"\n'
            '[[package]]\nname="inner"\nversion="0.6.0"\n[[package]]\nname="unused"\nversion="1.0.0"\n')
        with patch.dict(os.environ, {'CARGO_HOME': str(cargo)}):
            context.install_dependency_context(self.tree)
        index = json.loads((self.tree / context.INDEX).read_text())
        self.assertEqual({(x['package'], x['version']) for x in index['dependencies']},
                         {('outer', '1.0.0'), ('inner', '0.5.1')})

    def test_model_capacity_retries_are_bounded_and_preserve_logs_and_model(self):
        for failures in (3, 4):
            with self.subTest(failures=failures):
                calls = []
                command = ['codex', 'exec', '--model', 'selected-model', '-']
                log = self.root / f'capacity-{failures}.log'
                def run(actual, **kwargs):
                    self.assertEqual(actual, command)
                    calls.append(kwargs['input'])
                    failed = len(calls) <= failures
                    kwargs['stdout'].write(b'ERROR: Selected model is at capacity.\n' if failed else b'finished\n')
                    return subprocess.CompletedProcess(actual, int(failed))
                with patch.object(engine.subprocess, 'run', side_effect=run), patch('time.sleep'):
                    outcome = engine.run_codex(command, log, 'review', None)
                self.assertEqual(len(calls), 4)
                self.assertEqual(outcome.returncode, int(failures == 4))
                self.assertEqual(log.read_text().count('Selected model is at capacity'), failures)

    def test_capacity_retry_limit_uses_global_configuration(self):
        for limit in (0, 1, 3):
            with self.subTest(limit=limit):
                def run(actual, **kwargs):
                    kwargs['stdout'].write(b'ERROR: Selected model is at capacity.\n')
                    return subprocess.CompletedProcess(actual, 1)
                with patch.dict(os.environ, {'RUST_STYLE_REVIEW_MAX_RETRIES': str(limit)}), \
                     patch.object(engine.subprocess, 'run', side_effect=run) as invoke, patch('time.sleep'):
                    engine.run_codex(['codex', 'exec'], self.root / f'limit-{limit}.log', 'review', None)
                self.assertEqual(invoke.call_count, limit + 1)

    def test_authentication_failure_is_not_retried(self):
        log = self.root / 'authentication.log'
        def run(actual, **kwargs):
            kwargs['stdout'].write(b'authentication failed\n')
            return subprocess.CompletedProcess(actual, 1)
        with patch.object(engine.subprocess, 'run', side_effect=run) as invoke, patch('time.sleep'):
            outcome = engine.run_codex(['codex', 'exec'], log, 'review', None)
        self.assertEqual(outcome.returncode, 1)
        self.assertEqual(invoke.call_count, 1)

    def test_workspace_routing_timeout_retries_and_only_classifies_the_final_failure(self):
        timeout = b'ERROR: Reconnecting... 5/5\nERROR: workspace routing discovery timed out\n'
        for final_output, code, kind in (
                (b'finished\n', 0, None),
                (timeout, 1, 'workspace_routing_timeout'),
                (b'ERROR: authentication failed\n', 1, 'agent_execution')):
            with self.subTest(final_output=final_output):
                log = self.root / 'routing.log'
                command = ['codex', 'exec', '--model', 'selected-model', '-']
                attempts = iter([(timeout, 1), (final_output, code)])

                def run(actual, **kwargs):
                    self.assertEqual(actual, command)
                    output, status = next(attempts)
                    kwargs['stdout'].write(output)
                    return subprocess.CompletedProcess(actual, status)

                with patch.dict(os.environ, {'RUST_STYLE_REVIEW_MAX_RETRIES': '1'}), \
                     patch.object(engine.subprocess, 'run', side_effect=run) as invoke, \
                     patch('time.sleep') as sleep:
                    outcome = engine.run_codex(command, log, 'review', None)
                self.assertEqual(invoke.call_count, 2)
                sleep.assert_called_once_with(30)
                self.assertEqual(outcome.returncode, code)
                self.assertTrue(log.read_bytes().startswith(timeout))
                if kind:
                    error = engine.AgentExecutionError(outcome.returncode, log, log.read_text())
                    self.assertEqual(error.record()['kind'], kind)

    def test_attr_repair_can_modify_directly_related_trait_declaration(self):
        trait = self.tree / 'src/contract.rs'
        trait.write_text('pub trait Api { fn value(&self) -> u32; }\n')
        (self.tree / 'src/lib.rs').write_text('mod contract;\npub struct Owner;\n'
            'impl contract::Api for Owner { fn value(&self) -> u32 { 1 } }\n')
        def agent(command, log, prompt, env):
            self.assertIn('主文件不是唯一可修改路径', prompt)
            self.assertIn('trait 声明', prompt)
            self.assertIn('不要重复添加', prompt)
            trait.write_text('pub trait Api { #[must_use] fn value(&self) -> u32; }\n')
            result = self.result()
            result.update(read_paths=['src/lib.rs', 'src/contract.rs'], changed_paths=[{
                'path': 'src/contract.rs', 'change': 'MODIFIED', 'reason': '在主文件实现的 trait 声明处修正调用契约'}])
            return self.agent(result)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent,
            repair_findings=[{'id': 'ATTR-001', 'path': 'src/contract.rs', 'evidence': '需在关联 trait 声明处修正'}])
        self.assertEqual(set(result['changes']), {'src/contract.rs'})
        self.assertEqual(result['findings'], [])

    def test_proc_macro_sources_are_added_without_replacing_standard_library_root(self):
        library = self.root / 'toolchain/lib/rustlib/src/rust/library'
        for package in ('core', 'alloc', 'std'):
            target = library / package / 'src/lib.rs'
            target.parent.mkdir(parents=True)
            target.write_text('// installed source\n')
        command = subprocess.CompletedProcess([], 0, str(self.root / 'toolchain/bin/rustc') + '\n', '')
        real_run = subprocess.run
        with patch.object(context.subprocess, 'run', side_effect=lambda args, **kwargs:
                          command if args[0] == 'rustup' else real_run(args, **kwargs)):
            context.install_dependency_context(self.tree)
            old = json.loads((self.tree / context.INDEX).read_text())['standard_library']
            previous = engine.fingerprint(self.tree, [context.INDEX])[context.INDEX]
            target = library / 'proc_macro/src/lib.rs'
            target.parent.mkdir(parents=True)
            target.write_text('#[must_use]\npub struct TokenStream;\n')
            owned = context.install_dependency_context(self.tree)
            new = json.loads((self.tree / context.INDEX).read_text())['standard_library']
            current = engine.fingerprint(self.tree, [context.INDEX])[context.INDEX]
            proc_path = new.get('additional_sources', {}).get('proc_macro', {}).get('root', '') + '/proc_macro/src/lib.rs'
            target.write_text('pub struct TokenStream;\n')
            context.install_dependency_context(self.tree)
            self.assertFalse(context.compatible_index_change(self.tree, current,
                engine.fingerprint(self.tree, [context.INDEX])[context.INDEX], [proc_path]))
        self.assertEqual(old['root'], new['root'])
        self.assertIn('additional_sources', new)
        record = new['additional_sources']['proc_macro']
        relative = record['root'] + '/proc_macro/src/lib.rs'
        self.assertIn(relative, owned)
        self.assertEqual((self.tree / relative).read_text(), '#[must_use]\npub struct TokenStream;\n')
        # Adding proc_macro must preserve reviews that only read core sources.
        core = old['root'] + '/core/src/lib.rs'
        self.assertEqual((self.tree / core).read_text(), '// installed source\n')
        self.assertTrue(context.compatible_index_change(self.tree, previous,
            engine.fingerprint(self.tree, [context.INDEX])[context.INDEX], [core]))

    def test_report_correction_schema_requires_every_cumulative_changed_path(self):
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            if len(calls) == 1:
                (self.tree / 'src/lib.rs').write_text('/// Value.\npub fn value() {}\n')
                (self.tree / 'src/helper.rs').write_text('pub fn help() {}\n')
            else:
                schema = json.loads(Path(command[command.index('--output-schema') + 1]).read_text())
                changed = schema['properties']['changed_paths']
                self.assertIn('minItems', changed)
                self.assertEqual(changed['minItems'], 2)
                self.assertEqual(changed['maxItems'], 2)
                self.assertEqual([x['properties']['path']['enum'][0] for x in changed['items']['anyOf']],
                                 ['src/helper.rs', 'src/lib.rs'])
                self.assertIn('本任务原始快照优先于技能', prompt)
                result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '补充文档'}]
                result['changed_paths'].append({'path': 'src/helper.rs', 'change': 'ADDED', 'reason': '主文件 helper'})
            return self.agent(result)(command, log, prompt, env)
        returned = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(set(returned['changes']), {'src/lib.rs', 'src/helper.rs'})
        self.assertEqual(len(calls), 2)

    def test_dependency_context_follows_direct_lock_edge_for_multiple_major_versions(self):
        dependency = self.root / 'syn'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="syn"\nversion="2.0.119"\n')
        (dependency / 'src/lib.rs').write_text('pub type Result<T> = std::result::Result<T, ()>;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nparser={package="syn",version="2"}\n')
        (self.tree / 'Cargo.lock').write_text('version=4\n[[package]]\nname="example"\nversion="0.1.0"\n'
            'dependencies=["syn 2.0.119"]\n[[package]]\nname="syn"\nversion="2.0.119"\n'
            '[[package]]\nname="syn"\nversion="3.0.6"\n')
        with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'empty-cargo')}):
            context.install_dependency_context(self.tree)
        index = json.loads((self.tree / context.INDEX).read_text())
        self.assertEqual(index['missing'], [])
        self.assertEqual([(x['package'], x['version']) for x in index['dependencies']], [('syn', '2.0.119')])

    def test_dependency_context_does_not_guess_between_multiple_direct_lock_edges(self):
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nsyn="2"\n')
        (self.tree / 'Cargo.lock').write_text('version=4\n[[package]]\nname="example"\nversion="0.1.0"\n'
            'dependencies=["syn 2.0.119", "syn 3.0.6"]\n[[package]]\nname="syn"\nversion="2.0.119"\n'
            '[[package]]\nname="syn"\nversion="3.0.6"\n')
        with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'empty-cargo')}):
            context.install_dependency_context(self.tree)
        index = json.loads((self.tree / context.INDEX).read_text())
        self.assertEqual(index['dependencies'], [])
        self.assertIsNone(index['missing'][0]['version'])

    def test_deferred_ui_line_snapshot_repair_survives_interruption(self):
        source = 'tests/ui/fail.rs'
        target = self.tree / source
        target.parent.mkdir(parents=True)
        target.write_text('fn main() { invalid(); }\n')
        snapshot = target.with_suffix('.stderr')
        snapshot.write_text('error: invalid\n --> tests/ui/fail.rs:1:13\n  |\n1 | fn main() { invalid(); }\n  |             ^^^^^^^\n')
        self.git('add', 'tests')
        self.git('commit', '-qm', 'UI fixture')
        target.write_text('// earlier task header\nfn main() { invalid(); }\n')
        logs = self.root / 'logs'
        def interrupted(command, log, prompt, env):
            snapshot.write_text(snapshot.read_text().replace(':1:13', ':2:13').replace('1 |', '2 |'))
            log.write_text('interrupted')
            return subprocess.CompletedProcess(command, 1)
        with self.assertRaises(RuntimeError):
            engine.review_one(self.tree, source, logs, run_agent=interrupted)
        result = self.result()
        relative = snapshot.relative_to(self.tree).as_posix()
        result.update(main_file=source, read_paths=[source, relative],
                      changed_paths=[{'path': relative, 'change': 'MODIFIED', 'reason': '同步前一任务引入的源码行号'}])
        accepted = engine.review_one(self.tree, source, logs, run_agent=self.agent(result))
        self.assertEqual(set(accepted['changes']), {relative})
        self.assertEqual(target.read_text(), '// earlier task header\nfn main() { invalid(); }\n')

    def test_legacy_cached_review_survives_standard_library_index_addition(self):
        import hashlib
        logs = self.root / 'logs'
        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=self.agent(self.result()))
        index = json.loads((self.tree / context.INDEX).read_text())
        index.pop('standard_library')
        digest = hashlib.sha256((json.dumps(index, ensure_ascii=False, indent=2) + '\n').encode()).hexdigest()
        accepted = logs / 'task-0001.accepted.json'
        cached = json.loads(accepted.read_text())
        cached['inputs'][context.INDEX]['digest'] = digest
        accepted.write_text(json.dumps(cached))
        def unexpected(*args):
            self.fail('仅补充标准库索引不应重新调用审查 agent')
        returned = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=unexpected)
        self.assertEqual(returned['inputs'][context.INDEX],
                         engine.fingerprint(self.tree, [context.INDEX])[context.INDEX])

    def test_org_repair_requires_completion_within_shared_attempt_budget(self):
        def agent(command, log, prompt, env):
            self.assertIn('本次调用应完成所有可独立迁移的类型', prompt)
            self.assertIn('跨轮次和 resume 共用有限调用额度', prompt)
            self.assertNotIn('调度器会识别主文件类型数量下降', prompt)
            self.assertNotIn('不要求一轮完成全部类型迁移', prompt)
            self.assertIn('类型别名', prompt)
            self.assertIn('剩余项继续记入 unresolved', prompt)
            self.assertIn('不能仅因尚未满足 ORG-001 就同时判 ORG-002 失败', prompt)
            return self.agent(self.result())(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent,
            repair_findings=[{'id': 'ORG-001', 'path': 'src/lib.rs', 'evidence': '多个 ABI 别名'}])

    def test_inline_test_retry_prioritizes_remaining_moves_from_accepted_review(self):
        main = 'src/lib.rs'
        source = self.tree / main
        logs = self.root / 'logs'
        source.write_text(
            '#[cfg(test)]\nmod tests {\n'
            '    #[test]\n    fn test_moved() {}\n'
            '    #[test]\n    fn test_pending() {}\n'
            '    #[test]\n    fn test_private() {}\n}\n')
        old = self.result()
        finding = {'id': 'TEST-001', 'path': main, 'evidence': 'One test still needs migration'}
        old['unresolved'] = [finding]
        old['inline_tests'] = [
            {'path': main, 'function': name, 'line': line, 'conclusion': conclusion,
             'access_boundary_evidence': evidence}
            for name, line, conclusion, evidence in (
                ('test_moved', 4, 'MOVE_TO_SRC_TESTS', 'already moved'),
                ('test_pending', 6, 'MOVE_TO_SRC_TESTS', 'crate contract'),
                ('test_private', 8, 'KEEP_INLINE', 'private field'))]
        target = 'src/tests/lib_tests.rs'
        old['read_paths'].append(target)
        old['changed_paths'] = [
            {'path': main, 'change': 'MODIFIED', 'reason': 'Remove migrated test'},
            {'path': target, 'change': 'ADDED', 'reason': 'Mirror the crate test'}]

        def move_first_test():
            (self.tree / target).parent.mkdir()
            (self.tree / target).write_text('#[test]\nfn test_moved() {}\n')
            source.write_text(source.read_text().replace('    #[test]\n    fn test_moved() {}\n', ''))

        engine.review_one(self.tree, main, logs, run_agent=self.agent(old, move_first_test))
        prompt_prefix = '优先修复已定位的内嵌测试'
        baseline = source.read_text()
        source.write_text('// external change\n' + baseline)
        self.assertEqual(engine.pending_inline_test_moves(self.tree, main, logs), [])
        source.write_text(baseline)

        def finish_migration(command, log, prompt, env):
            self.assertTrue(prompt.startswith(prompt_prefix))
            priority, _, _ = prompt.partition('主审 main_file:')
            self.assertIn('test_pending', priority)
            self.assertIn('"line": 4', priority)
            self.assertIn('crate contract', priority)
            self.assertNotIn('test_moved', priority)
            self.assertNotIn('test_private', priority)
            schema = json.loads(Path(command[command.index('--output-schema') + 1]).read_text())
            self.assertEqual(schema['properties']['inline_tests']['minItems'], 2)
            result = self.result()
            result['inline_tests'] = [{**item, 'line': item['line'] - 2}
                                      for item in old['inline_tests'][1:]]
            result['read_paths'].append(target)
            result['changed_paths'] = [
                {'path': main, 'change': 'MODIFIED', 'reason': 'Remove remaining migrated test'},
                {'path': target, 'change': 'MODIFIED', 'reason': 'Finish crate test migration'}]

            def edit():
                source.write_text(baseline.replace('    #[test]\n    fn test_pending() {}\n', ''))
                destination = self.tree / target
                destination.write_text(destination.read_text() + '#[test]\nfn test_pending() {}\n')

            return self.agent(result, edit)(command, log, prompt, env)

        accepted = engine.review_one(self.tree, main, logs, run_agent=finish_migration,
                                     repair_findings=[finding])
        self.assertEqual(accepted['findings'], [])
        self.assertEqual({item['id'] for item in accepted['rules']}, state.rule_ids())
        self.assertIn('fn test_private()', source.read_text())
        self.assertIn('fn test_pending()', (self.tree / target).read_text())

    def test_focused_org_repair_verifies_move_and_cannot_replace_full_review(self):
        main = 'src/lib.rs'
        owner = 'src/native/process.rs'
        (self.tree / main).write_text('mod native { pub struct Process; }\n')
        logs = self.root / 'logs'
        calls = []

        def agent(command, log, prompt, env):
            calls.append(prompt)
            self.assertIn('本次只做 ORG-001 定向迁移', prompt)
            (self.tree / main).write_text('mod native { mod process; pub use process::Process; }\n')
            (self.tree / owner).parent.mkdir()
            (self.tree / owner).write_text('pub struct Process;\n')
            result = self.result()
            result['rules'] = [{'id': 'ORG-001', 'status': 'FIXED', 'evidence': 'Process moved'}]
            result['read_paths'].append(owner)
            result['changed_paths'] = [
                {'path': main, 'change': 'MODIFIED', 'reason': 'Register owner'},
                {'path': owner, 'change': 'ADDED', 'reason': 'Own Process'}]
            result['org_targets'] = [{'symbol': 'native::Process', 'source': main, 'owner': owner,
                                      'module_entry': main, 'status': 'MOVED'}]
            return self.agent(result)(command, log, prompt, env)

        result = engine.review_one(self.tree, main, logs, run_agent=agent, org_repair=True)
        self.assertEqual(result['org_moves'], result['org_targets'])
        self.assertEqual(len(calls), 1)
        full = engine.review_one(self.tree, main, logs, run_agent=self.agent(self.result()))
        self.assertNotEqual(full['result_path'], result['result_path'])
        self.assertEqual(len(full['rules']), len(state.rule_ids()))

    def test_test003_repair_preserves_cargo_target_gate_and_relative_fixture(self):
        source = 'tests/node_bridge.rs'
        target = 'tests/node_bridge/main.rs'
        (self.tree / 'tests/fixtures').mkdir(parents=True)
        (self.tree / 'tests/fixtures/case.txt').write_text('fixture\n')
        (self.tree / source).write_text(
            '#![cfg(feature = "test-support")]\n'
            '#[test]\nfn test_worker_fixture() {\n'
            '    assert_eq!(include_str!("fixtures/case.txt"), "fixture\\n");\n}\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[features]\ntest-support=[]\n')
        original_manifest = manifest.read_bytes()

        def cargo(*args):
            result = subprocess.run(['cargo', *args], cwd=self.tree, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        def targets():
            metadata = json.loads(cargo('metadata', '--offline', '--no-deps', '--format-version=1'))
            return sorted(item['name'] for package in metadata['packages']
                          for item in package['targets'] if item['kind'] == ['test'])

        names = targets()
        listed = cargo('test', '--offline', '--test', 'node_bridge', '--features', 'test-support', '--', '--list')
        self.assertIn('test_worker_fixture: test', listed)

        def agent(command, log, prompt, env):
            self.assertIn('tests/<target>/main.rs', prompt)
            self.assertIn('autotests', prompt)
            self.assertIn('include_str!', prompt)
            self.assertIn('crate 级属性', prompt)
            self.assertIn('显式 [[test]]', prompt)
            destination = self.tree / target
            destination.parent.mkdir()
            destination.write_text((self.tree / source).read_text().replace(
                '"fixtures/case.txt"', '"../fixtures/case.txt"'))
            (self.tree / source).unlink()
            result = self.result()
            result.update(main_file=source, read_paths=[source, target, 'Cargo.toml', 'tests/fixtures/case.txt'],
                          changed_paths=[{'path': source, 'change': 'MOVED_FROM', 'reason': '保留测试目标名'},
                                         {'path': target, 'change': 'MOVED_TO', 'reason': '使用 Cargo main.rs 入口并同步 fixture 路径'}])
            return self.agent(result)(command, log, prompt, env)

        returned = engine.review_one(self.tree, source, self.root / 'logs', run_agent=agent,
            repair_findings=[{'id': 'TEST-003', 'path': source, 'evidence': '改名会改变自动发现目标名，禁止修改 manifest'}])
        self.assertEqual(set(returned['changes']), {source, target})
        self.assertEqual(returned['findings'], [])
        self.assertEqual(manifest.read_bytes(), original_manifest)
        self.assertEqual(targets(), names)
        self.assertEqual(cargo('test', '--offline', '--test', 'node_bridge', '--features', 'test-support', '--', '--list'), listed)
        self.assertIn('1 passed', cargo('test', '--offline', '--test', 'node_bridge', '--features', 'test-support'))
        self.assertNotIn('test_worker_fixture: test', cargo('test', '--offline', '--test', 'node_bridge', '--', '--list'))

    def test_standard_library_context_uses_installed_project_toolchain(self):
        sysroot = self.root / 'toolchain'
        library = sysroot / 'lib/rustlib/src/rust/library'
        for package, source in [('core', 'future/future.rs'), ('alloc', 'sync.rs')]:
            target = library / package / 'src' / source
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f'// {package} source\n')
        command = subprocess.CompletedProcess([], 0, str(sysroot / 'bin/rustc') + '\n', '')
        real_run = subprocess.run
        with patch.object(context.subprocess, 'run', side_effect=lambda args, **kwargs:
                          command if args[0] == 'rustup' else real_run(args, **kwargs)) as run:
            owned = context.install_dependency_context(self.tree)
        run.assert_any_call(['rustup', 'which', 'rustc'], cwd=self.tree,
                            capture_output=True, text=True, timeout=10)
        index = json.loads((self.tree / context.CONTEXT / 'index.json').read_text())
        record = index['standard_library']
        self.assertEqual(record['source'], str(library))
        copied = self.tree / record['root'] / 'alloc/src/sync.rs'
        self.assertEqual(copied.read_text(), '// alloc source\n')
        self.assertIn(copied.relative_to(self.tree).as_posix(), owned)

    def test_missing_rust_src_is_installed_for_selected_toolchain(self):
        sysroot = self.root / 'toolchains' / '1.95.0-x86_64-unknown-linux-gnu'
        library = sysroot / 'lib/rustlib/src/rust/library'
        def run(args, **kwargs):
            if args[:2] == ['rustup', 'which']:
                return subprocess.CompletedProcess(args, 0, str(sysroot / 'bin/rustc') + '\n', '')
            self.assertEqual(args, ['rustup', 'component', 'add', 'rust-src', '--toolchain', sysroot.name])
            source = library / 'core/src/lib.rs'
            source.parent.mkdir(parents=True)
            source.write_text('// source')
            return subprocess.CompletedProcess(args, 0, '', '')
        with patch.object(context.subprocess, 'run', side_effect=run):
            record = context._standard_library_context(self.tree, set())
        self.assertIn('root', record)

    def test_failed_rust_src_install_is_reported(self):
        command = subprocess.CompletedProcess([], 0, str(self.root / 'absent/bin/rustc') + '\n', '')
        failure = subprocess.CompletedProcess([], 1, '', 'install failed')
        real_run = subprocess.run
        with patch.object(context.subprocess, 'run', side_effect=lambda args, **kwargs:
                          (command if args[1] == 'which' else failure) if args[0] == 'rustup' else real_run(args, **kwargs)) as run:
            context.install_dependency_context(self.tree)
        self.assertEqual(sum(call.args[0][0] == 'rustup' for call in run.call_args_list), 2)
        index = json.loads((self.tree / context.CONTEXT / 'index.json').read_text())
        self.assertIn('rust-src', index['standard_library']['missing'])
        self.assertNotIn('root', index['standard_library'])

    def test_method_repair_requires_moving_complete_method_blocks(self):
        def agent(command, log, prompt, env):
            self.assertIn('METHOD-001 续修要求', prompt)
            self.assertIn('连同文档、属性和 cfg', prompt)
            self.assertIn('不移动 trait 方法', prompt)
            return self.agent(self.result())(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent,
            repair_findings=[{'id': 'METHOD-001', 'path': 'src/lib.rs', 'evidence': '可见性交错'}])

    def test_ui_diagnostic_snapshot_survives_interruption_and_resume(self):
        for source in ('tests/ui/controller_duplicate_route.rs',
                       'derive/tests/ui_roles/fail/duplicate_reflect.rs',
                       'derive/tests/ui_roles/fail/hash_requires_eq.rs',
                       'derive/tests/ui_roles/fail/reflect_crate_helper.rs'):
            with self.subTest(source=source):
                target = self.tree / source
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('fn main() { invalid(); }\n')
                snapshot = target.with_suffix('.stderr')
                snapshot.write_text('error: invalid\n --> case.rs:1:1\n')
                self.git('add', source, str(snapshot.relative_to(self.tree)))
                self.git('commit', '-qm', 'UI fixture')
                logs = self.root / source.replace('/', '-')
                def interrupted(command, log, prompt, env):
                    target.write_text('// header\nfn main() { invalid(); }\n')
                    snapshot.write_text('error: invalid\n --> case.rs:2:1\n')
                    log.write_text('interrupted')
                    return subprocess.CompletedProcess(command, 1)
                with self.assertRaises(RuntimeError):
                    engine.review_one(self.tree, source, logs, run_agent=interrupted)
                result = self.result()
                result.update(main_file=source, read_paths=[source, snapshot.relative_to(self.tree).as_posix()],
                              changed_paths=[{'path': p, 'change': 'MODIFIED', 'reason': '同步 UI 位置'}
                                             for p in (source, snapshot.relative_to(self.tree).as_posix())])
                accepted = engine.review_one(self.tree, source, logs, run_agent=self.agent(result))
                self.assertEqual(set(accepted['changes']), {item['path'] for item in result['changed_paths']})
                self.assertIn('error: invalid', snapshot.read_text())

    def test_unpaired_diagnostic_snapshot_cannot_bypass_non_rust_guard(self):
        snapshot = self.tree / 'src/unrelated.stderr'
        with self.assertRaisesRegex(ValueError, '非 Rust|配套'):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                run_agent=self.agent(self.result(), lambda: snapshot.write_text('error: unrelated\n')))

    def test_task_schema_prevents_external_inline_test_records(self):
        child = self.tree / 'src/lib/tests.rs'
        child.parent.mkdir()
        child.write_text('#[test]\nfn private_test() {}\n')
        (self.tree / 'src/lib.rs').write_text('#[cfg(test)] mod tests;\n')
        def agent(command, log, prompt, env):
            schema = json.loads(Path(command[command.index('--output-schema') + 1]).read_text())
            self.assertEqual(schema['properties']['inline_tests'].get('maxItems'), 0,
                             '无主文件候选时 schema 必须禁止上报子文件测试')
            return self.agent(self.result())(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)

    def test_task_schema_binds_inline_test_original_identity(self):
        (self.tree / 'src/lib.rs').write_text('#[test]\nfn r#sample() {}\n')
        def agent(command, log, prompt, env):
            schema = json.loads(Path(command[command.index('--output-schema') + 1]).read_text())
            inline = schema['properties']['inline_tests']
            self.assertEqual(inline.get('minItems'), 1)
            self.assertEqual(inline.get('maxItems'), 1)
            alternative = inline['items']['anyOf'][0]['properties']
            self.assertEqual(alternative['path']['enum'], ['src/lib.rs'])
            self.assertEqual(alternative['function']['enum'], ['r#sample'])
            self.assertEqual(alternative['line']['enum'], [2])
            result = self.result()
            result['inline_tests'] = [{'path': 'src/lib.rs', 'function': 'r#sample', 'line': 2,
                'conclusion': 'KEEP_INLINE', 'access_boundary_evidence': 'private state'}]
            return self.agent(result)(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)

    def test_org_repair_has_incremental_split_and_public_path_contract(self):
        for source in ('src/__private.rs', 'src/metadata_vocabulary.rs'):
            with self.subTest(source=source):
                (self.tree / source).write_text('pub struct First;\npub trait Second {}\n')
                def agent(command, log, prompt, env):
                    self.assertIn('逐个类型', prompt)
                    self.assertIn('pub use', prompt)
                    self.assertIn('原有公开路径', prompt)
                    result = self.result()
                    result.update(main_file=source, read_paths=[source])
                    return self.agent(result)(command, log, prompt, env)
                engine.review_one(self.tree, source, self.root / Path(source).stem,
                    repair_findings=[{'id': 'ORG-001', 'path': source, 'evidence': '多个互相引用类型'}],
                    run_agent=agent)

    def test_doc_examples_allow_framework_created_values_without_public_constructor(self):
        for source in ('src/typed_task_context.rs', 'src/contract_temp_failure.rs'):
            with self.subTest(source=source):
                (self.tree / source).write_text('pub struct Context { private: () }\n')
                def agent(command, log, prompt, env):
                    self.assertIn(engine.rule_section('DOC-003'), prompt)
                    result = self.result()
                    result.update(main_file=source, read_paths=[source])
                    return self.agent(result)(command, log, prompt, env)
                engine.review_one(self.tree, source, self.root / Path(source).stem,
                    repair_findings=[{'id': 'DOC-003', 'path': source, 'evidence': '没有 public new'}],
                    run_agent=agent)

    def test_worker_receives_exact_locked_sibling_dependency_sources(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('#[must_use]\npub struct FsError;\npub struct TemporaryResource;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs="0.3"\n')
        (self.tree / 'Cargo.lock').write_text('version=4\n[[package]]\nname="qubit-fs"\nversion="0.3.0"\nsource="registry+https://github.com/rust-lang/crates.io-index"\n')
        def agent(command, log, prompt, env):
            index = self.tree / '.codex/rust-style-dependencies/index.json'
            self.assertTrue(index.is_file(), 'worker 缺少实际依赖源码索引')
            record = json.loads(index.read_text())['dependencies'][0]
            self.assertEqual((record['package'], record['version']), ('qubit-fs', '0.3.0'))
            self.assertIn('must_use', (self.tree / record['root'] / 'src/lib.rs').read_text())
            self.assertIn('TemporaryResource', (self.tree / record['root'] / 'src/lib.rs').read_text())
            self.assertIn('rust-style-dependencies/index.json', prompt)
            return self.agent(self.result())(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)

    def test_worker_does_not_substitute_a_different_dependency_version(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.2.2"\n')
        (dependency / 'src/lib.rs').write_text('pub struct OldType;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs="0.3"\n')
        (self.tree / 'Cargo.lock').write_text('version=4\n[[package]]\nname="qubit-fs"\nversion="0.3.0"\n')
        def agent(command, log, prompt, env):
            index = self.tree / '.codex/rust-style-dependencies/index.json'
            self.assertTrue(index.exists())
            data = json.loads(index.read_text())
            self.assertEqual(data['dependencies'], [])
            self.assertEqual(data['missing'][0]['version'], '0.3.0')
            return self.agent(self.result())(command, log, prompt, env)
        with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'empty-cargo')}):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)

    def test_exact_dependency_selects_matching_version_from_multiple_locked_versions(self):
        dependency = self.root / 'windows-sys'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="windows-sys"\nversion="0.61.2"\n')
        (dependency / 'src/lib.rs').write_text('pub type BOOL = i32;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() +
            '[target.\'cfg(windows)\'.dependencies]\nwindows-sys="=0.61.2"\n')
        (self.tree / 'Cargo.lock').write_text('version=4\n' + ''.join(
            f'[[package]]\nname="windows-sys"\nversion="{version}"\n'
            for version in ('0.52.0', '0.60.2', '0.61.2')))
        with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'empty-cargo')}):
            engine.install_dependency_context(self.tree)
        index = json.loads((self.tree / '.codex/rust-style-dependencies/index.json').read_text())
        self.assertEqual(index['missing'], [])
        self.assertEqual([(item['package'], item['version']) for item in index['dependencies']],
                         [('windows-sys', '0.61.2')])

    def test_exact_dependency_does_not_select_unrelated_single_locked_version(self):
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nwindows-sys="=0.61.2"\n')
        (self.tree / 'Cargo.lock').write_text(
            'version=4\n[[package]]\nname="windows-sys"\nversion="0.52.0"\n')
        with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'empty-cargo')}):
            engine.install_dependency_context(self.tree)
        index = json.loads((self.tree / '.codex/rust-style-dependencies/index.json').read_text())
        self.assertEqual(index['dependencies'], [])
        self.assertEqual(index['missing'][0]['version'], '0.61.2')

    def test_repair_preserves_existing_worker_edits_and_rechecks_findings_against_rules(self):
        (self.tree / 'src/lib.rs').write_text('// previous worker edit\npub fn example() {}\n')
        def agent(command, log, prompt, env):
            self.assertIn('工作树已有差异是预期状态', prompt)
            self.assertIn('不能仅因已有未提交差异而放弃', prompt)
            self.assertIn('历史发现不是规则依据', prompt)
            self.assertIn('逐项导入', prompt)
            return self.agent(self.result())(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent,
            repair_findings=[{'id': 'IMPORT-001', 'path': 'src/lib.rs', 'evidence': '同模块分开导入'}])

    def test_dependency_path_is_resolved_against_original_repo_for_fixture_worker(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('pub struct TemporaryResource;\n')
        fixture = self.tree / 'fixtures/s3-contract'
        (fixture / 'src').mkdir(parents=True)
        (fixture / 'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.1.0"\n'
            '[dependencies]\nqubit-fs={path="../../../rs-fs",version="0.3"}\n')
        (fixture / 'src/error_mapper.rs').write_text('pub fn map() {}\n')
        self.git('add', 'fixtures')
        self.git('commit', '-qm', 'nested fixture')
        worker = self.root / 'run/worker-1'
        self.git('worktree', 'add', '--detach', str(worker), 'HEAD')
        path = 'fixtures/s3-contract/src/error_mapper.rs'
        def agent(command, log, prompt, env):
            data = json.loads((worker / '.codex/rust-style-dependencies/index.json').read_text())
            self.assertEqual(data['missing'], [])
            self.assertEqual(data['dependencies'][0]['source'], str(dependency))
            result = self.result()
            result.update(main_file=path, read_paths=[path])
            return self.agent(result)(command, log, prompt, env)
        engine.review_one(worker, path, self.root / 'logs', run_agent=agent,
            repair_findings=[{'id': 'COMP-001', 'path': path, 'evidence': '缺少资源移动类型'}])
        self.assertEqual((dependency / 'src/lib.rs').read_text(), 'pub struct TemporaryResource;\n')

    def test_dependency_copies_cannot_be_modified_as_related_rust_files(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('pub struct Type;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs={path="../rs-fs"}\n')
        def agent(command, log, prompt, env):
            index = json.loads((self.tree / '.codex/rust-style-dependencies/index.json').read_text())
            path = index['dependencies'][0]['root'] + '/src/lib.rs'
            (self.tree / path).write_text('pub struct Changed;\n')
            result = self.result()
            result['read_paths'].append(path)
            result['changed_paths'] = [{'path': path, 'change': 'MODIFIED', 'reason': '不能改变依赖'}]
            return self.agent(result)(command, log, prompt, env)
        for ignored in (False, True):
            with self.subTest(ignored=ignored):
                if ignored:
                    (self.tree / '.gitignore').write_text('.codex/\n')
                with self.assertRaisesRegex(ValueError, '禁止修改审查输入'):
                    engine.review_one(self.tree, 'src/lib.rs', self.root / f'logs-{ignored}', run_agent=agent)
        self.assertEqual((dependency / 'src/lib.rs').read_text(), 'pub struct Type;\n')

    def test_context_uses_ignored_original_lockfile_in_real_worker(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('pub struct Type;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs="0.3"\n')
        (self.tree / '.gitignore').write_text('Cargo.lock\n')
        (self.tree / 'Cargo.lock').write_text('version=4\n[[package]]\nname="qubit-fs"\nversion="0.3.0"\n')
        self.git('add', 'Cargo.toml', '.gitignore')
        self.git('commit', '-qm', 'ignored library lock')
        worker = self.root / 'run/worker-1'
        self.git('worktree', 'add', '--detach', str(worker), 'HEAD')
        self.assertFalse((worker / 'Cargo.lock').exists())
        def agent(command, log, prompt, env):
            index = json.loads((worker / '.codex/rust-style-dependencies/index.json').read_text())
            self.assertEqual([(item['package'], item['version']) for item in index['dependencies']],
                             [('qubit-fs', '0.3.0')])
            self.assertEqual(index['missing'], [])
            return self.agent(self.result())(command, log, prompt, env)
        engine.review_one(worker, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertFalse((worker / 'Cargo.lock').exists(), '只读上下文不向项目树生成锁文件')

    def test_removed_dependency_module_is_absent_from_current_snapshot(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('mod removed;\n')
        (dependency / 'src/removed.rs').write_text('pub struct Type;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs={path="../rs-fs"}\n')
        engine.install_dependency_context(self.tree)
        index = self.tree / '.codex/rust-style-dependencies/index.json'
        previous = json.loads(index.read_text())['dependencies'][0]['root']
        (dependency / 'src/removed.rs').unlink()
        (dependency / 'src/lib.rs').write_text('pub struct Type;\n')
        engine.install_dependency_context(self.tree)
        current = json.loads(index.read_text())['dependencies'][0]['root']
        self.assertNotEqual(current, previous)
        self.assertFalse((self.tree / current / 'src/removed.rs').exists())
        self.assertTrue((self.tree / previous / 'src/removed.rs').exists(), '保留旧诊断现场')

    def test_report_cannot_use_retired_dependency_snapshot_as_current_context(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('pub struct Type;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs={path="../rs-fs"}\n')
        engine.install_dependency_context(self.tree)
        index = self.tree / '.codex/rust-style-dependencies/index.json'
        previous = json.loads(index.read_text())['dependencies'][0]['root']
        (dependency / 'src/lib.rs').write_text('#[must_use]\npub struct Type;\n')
        result = self.result()
        result['read_paths'].append(previous + '/src/lib.rs')
        with self.assertRaisesRegex(ValueError, '过期依赖'):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=self.agent(result))

    def test_nonexistent_dependency_read_is_report_error_not_stale_requirement(self):
        calls = []
        missing = '.codex/rust-style-dependencies/example-1/abc/src/missing.rs'
        def agent(command, log, prompt, env):
            calls.append(prompt)
            report = self.result()
            if len(calls) == 1:
                report['read_paths'].append(missing)
            else:
                self.assertIn('不存在或不属于当前快照', prompt)
                self.assertIn('不得要求读取该路径', prompt)
            return self.agent(report)(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)

    def test_stale_context_correction_names_current_path_and_pins_retry_snapshot(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        source = dependency / 'src/lib.rs'
        source.write_text('pub struct Type;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs={path="../rs-fs"}\n')
        engine.install_dependency_context(self.tree)
        index = self.tree / context.INDEX
        retired = json.loads(index.read_text())['dependencies'][0]['root'] + '/src/lib.rs'
        source.write_text('#[must_use]\npub struct Type;\n')
        calls = []
        def agent(command, log, prompt, env):
            current = json.loads(index.read_text())['dependencies'][0]['root'] + '/src/lib.rs'
            calls.append(current)
            report = self.result()
            if len(calls) == 1:
                source.write_text('// external concurrent revision\npub struct Type;\n')
                report['read_paths'].append(retired)
            else:
                self.assertIn(current, prompt, '校正必须明确指出可实际读取的当前路径')
                self.assertEqual(current, calls[0], '同一任务报告重试不得重新采样外部依赖')
                report['read_paths'].append(current)
            return self.agent(report)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)
        self.assertIn(calls[0], result['read_paths'])

    def test_unchanged_file_in_retired_dependency_snapshot_is_verified_against_current(self):
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('pub struct Type;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs={path="../rs-fs"}\n')
        engine.install_dependency_context(self.tree)
        index = self.tree / context.INDEX
        retired = json.loads(index.read_text())['dependencies'][0]['root'] + '/src/lib.rs'
        (dependency / 'src/unrelated.rs').write_text('// unrelated dependency change\n')
        report = self.result()
        report['read_paths'].append(retired)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                   run_agent=self.agent(report))
        current = json.loads(index.read_text())['dependencies'][0]['root'] + '/src/lib.rs'
        self.assertNotEqual(current, retired)
        self.assertIn(retired, result['read_paths'], '保留真实读取记录')
        self.assertEqual(result['dependency_context_aliases'], {retired: current})
        self.assertIn(current, result['inputs'], '当前文件变化必须使缓存失效')

    def test_ignored_dependency_snapshot_revision_change_preserves_interrupted_edits(self):
        (self.tree / '.gitignore').write_text('.codex/\n')
        dependency = self.root / 'rs-fs'
        (dependency / 'src').mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="qubit-fs"\nversion="0.3.0"\n')
        (dependency / 'src/lib.rs').write_text('pub struct Type;\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nqubit-fs={path="../rs-fs"}\n')
        logs = self.root / 'logs'
        def interrupted(command, log, prompt, env):
            (self.tree / 'src/lib.rs').write_text('/// Retained edit.\npub fn value() {}\n')
            log.write_text('interrupted')
            return subprocess.CompletedProcess(command, 1)
        with self.assertRaises(RuntimeError):
            engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=interrupted)
        (dependency / 'src/lib.rs').write_text('#[must_use]\npub struct Type;\n')
        result = self.result()
        result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '保留中断改动'}]
        resumed = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=self.agent(result))
        self.assertEqual(set(resumed['changes']), {'src/lib.rs'})

    def test_legacy_interrupted_journal_accepts_new_scheduler_context_on_resume(self):
        logs = self.root / 'logs'
        logs.mkdir()
        before = state.capture_state(self.tree)
        (logs / 'task-0001.before.json').write_text(json.dumps({
            'main_file': 'src/lib.rs', 'mode': 'fix', 'before': before, 'candidates': []}))
        (logs / 'task-0001.log').write_text('interrupted old version')
        (self.tree / 'src/lib.rs').write_text('/// Retained edit.\npub fn value() {}\n')
        result = self.result()
        result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '恢复前次修改'}]
        returned = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=self.agent(result))
        self.assertEqual(set(returned['changes']), {'src/lib.rs'})
        self.assertTrue((self.tree / '.codex/rust-style-dependencies/index.json').is_file())

    def test_comp_repair_keeps_sequence_and_explicit_shared_state(self):
        for source in ('src/file_system_contract_suite/temp_file_check.rs',
                       'src/async_file_system_contract_suite/temp_file_check.rs'):
            with self.subTest(source=source):
                target = self.tree / source
                target.parent.mkdir(parents=True)
                target.write_text('pub fn check() {}\n')
                def agent(command, log, prompt, env):
                    self.assertIn('调用顺序、分支条件、早退和状态更新顺序不变', prompt)
                    self.assertIn('显式可变引用', prompt)
                    self.assertIn('资源类型和移动语义', prompt)
                    self.assertIn('准确版本', prompt)
                    result = self.result()
                    result.update(main_file=source, read_paths=[source])
                    return self.agent(result)(command, log, prompt, env)
                engine.review_one(self.tree, source, self.root / source.replace('/', '-'),
                    repair_findings=[{'id': 'COMP-001', 'path': source, 'evidence': '资源生命周期混杂'}],
                    run_agent=agent)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tree = self.root / 'repo'
        self.tree.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.com')
        (self.tree / 'src').mkdir()
        (self.tree / 'src/lib.rs').write_text('pub fn value() {}\n')
        (self.tree / 'Cargo.toml').write_text('[package]\nname="example"\nversion="0.1.0"\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.tree), *args], stderr=subprocess.PIPE)

    def result(self):
        return {'main_file': 'src/lib.rs', 'rules': [
            {'id': rule, 'status': 'N/A' if rule == 'VERIFY-001' else 'PASS', 'evidence': 'checked'}
            for rule in sorted(state.rule_ids())], 'inline_tests': [], 'read_paths': ['src/lib.rs'],
            'changed_paths': [], 'unresolved': [], 'validations': []}

    def agent(self, result, edit=None):
        def run(command, log, prompt, env):
            self.assertIn('不运行 Cargo', prompt)
            if edit:
                edit()
            Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(result))
            log.write_text('review completed\n')
            return subprocess.CompletedProcess(command, 0)
        return run

    def test_interrupted_pure_move_resumes_new_main_with_original_diff(self):
        logs = self.root / 'logs'
        def interrupted(command, log, prompt, env):
            (self.tree / 'src/lib.rs').rename(self.tree / 'src/value.rs')
            log.write_text('interrupted after move')
            return subprocess.CompletedProcess(command, 1)
        with self.assertRaises(RuntimeError):
            engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=interrupted)
        result = self.result()
        result['main_file'] = 'src/value.rs'
        result['read_paths'] = ['src/value.rs']
        result['changed_paths'] = [
            {'path': 'src/lib.rs', 'change': 'MOVED_FROM', 'reason': 'Preserve source bytes'},
            {'path': 'src/value.rs', 'change': 'MOVED_TO', 'reason': 'Preserve source bytes'}]
        accepted = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=self.agent(result))
        self.assertEqual(accepted['resolved_main_file'], 'src/value.rs')
        self.assertEqual(accepted['verified_moves'], {'src/lib.rs': 'src/value.rs'})
        self.assertEqual(set(accepted['changes']), {'src/lib.rs', 'src/value.rs'})
        self.assertNotIn('src/lib.rs', accepted['read_paths'])

    def test_matching_naming_exception_requires_policy_read_and_preservation(self):
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('[[exceptions]]\nrule="type-file-name"\npath="src/lib.rs"\nreason="Preserve existing module"\n')
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            if len(calls) > 1:
                result['read_paths'].append('.infra/style/exceptions.toml')
            return self.agent(result)(command, log, prompt, env)
        accepted = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)
        self.assertIn('.infra/style/exceptions.toml', accepted['inputs'])
        self.assertIn('不得为消除已豁免的诊断而移动', calls[0])

    def test_coverage_context_requires_reading_the_actual_exception_configuration(self):
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n[[exceptions]]\nrule="coverage-cfg"\npath="src/lib.rs"\nreason="Existing reviewed hook"\n')
        (self.tree / 'src/lib.rs').write_text('// qubit-style: allow coverage-cfg\n#[cfg(coverage)]\npub fn hook() {}\n')
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            if len(calls) > 1:
                self.assertIn('.infra/style/exceptions.toml', prompt)
                result['read_paths'].append('.infra/style/exceptions.toml')
            return self.agent(result)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)
        self.assertIn('.infra/style/exceptions.toml', result['inputs'])
        self.assertIn('Existing reviewed hook', calls[0])
        config.write_text(config.read_text().replace('Existing reviewed hook', 'Updated policy evidence'))
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 3)

    def test_ignored_policy_context_is_not_reported_as_deleted_during_correction(self):
        import re
        (self.tree / '.gitignore').write_text('.infra/style/\n')
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n')
        (self.tree / 'src/lib.rs').write_text('#[cfg(coverage)]\npub fn hook() {}\n')
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            if len(calls) > 1:
                match = re.search(r'现有累计净差异（不是相对 HEAD）：(\{[^\n]*\})', prompt)
                self.assertNotIn('.infra/style/exceptions.toml', json.loads(match[1]))
                result['read_paths'].append('.infra/style/exceptions.toml')
            return self.agent(result)(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)

    def test_provider_rejection_has_a_distinct_failure_type_and_is_not_retried(self):
        calls = []
        def agent(command, log, prompt, env):
            calls.append(command)
            log.write_text('ERROR: Invalid prompt: your prompt was flagged as potentially violating our usage policy.')
            return subprocess.CompletedProcess(command, 1)
        with self.assertRaisesRegex(RuntimeError, 'provider_rejection') as caught:
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(type(caught.exception).__name__, 'AgentExecutionError')
        self.assertEqual(len(calls), 1)
        self.assertTrue((self.root / 'logs/task-0001.before.json').is_file())

    def test_policy_companion_uses_original_task_snapshot_when_head_differs(self):
        config = self.tree / '.infra/style/exceptions.toml'
        config.parent.mkdir(parents=True)
        config.write_text('format=1\n[[exceptions]]\nrule="coverage-cfg"\npath="src/lib.rs"\nreason="HEAD policy"\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'policy baseline')
        config.write_text(config.read_text().replace('HEAD policy', 'User reviewed policy'))
        original = config.read_bytes()
        result = self.result()
        result['read_paths'].append('.infra/style/exceptions.toml')
        result['changed_paths'] = [
            {'path': 'src/lib.rs', 'change': 'MOVED_FROM', 'reason': 'Preserve source'},
            {'path': 'src/value.rs', 'change': 'MOVED_TO', 'reason': 'Preserve source'},
            {'path': '.infra/style/exceptions.toml', 'change': 'MODIFIED', 'reason': 'Keep policy attached to source'}]
        def edit():
            (self.tree / 'src/lib.rs').rename(self.tree / 'src/value.rs')
            config.write_text(config.read_text().replace('src/lib.rs', 'src/value.rs'))
        accepted = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                    run_agent=self.agent(result, edit))
        self.assertIn('.infra/style/exceptions.toml', accepted['changes'])
        snapshots = (self.root / 'logs/source-snapshots').glob('*.bin')
        self.assertTrue(any(p.read_bytes() == original for p in snapshots))
        self.assertIn('User reviewed policy', config.read_text())

    def test_valid_review_has_no_build_gate(self):
        def agent(command, log, prompt, env):
            self.assertEqual(command[command.index('--sandbox') + 1], 'workspace-write')
            return self.agent(self.result())(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                   run_agent=agent)
        self.assertEqual(result['changes'], {})

    def test_truncated_response_resumes_with_existing_edits_and_original_baseline(self):
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            if len(calls) == 1:
                (self.tree / 'src/lib.rs').write_text('/// Value.\npub fn value() {}\n')
                log.write_text('ERROR: Incomplete response returned, reason: max_output_tokens\n')
                return subprocess.CompletedProcess(command, 1)
            self.assertIn('max_output_tokens', prompt)
            self.assertIn('现有累计净差异', prompt)
            result = self.result()
            result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '恢复文档修改'}]
            return self.agent(result)(command, log, prompt, env)
        result = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(result['changes']), {'src/lib.rs'})

    def test_truncated_response_retry_is_bounded_and_other_exit_errors_are_not_retried(self):
        for message, expected in [('ERROR: Incomplete response returned, reason: max_output_tokens', 4),
                                  ('authentication failed', 1)]:
            with self.subTest(message=message):
                calls = []
                def agent(command, log, prompt, env):
                    calls.append(True)
                    log.write_text(message)
                    return subprocess.CompletedProcess(command, 1)
                with self.assertRaisesRegex(RuntimeError, 'agent 退出'):
                    engine.review_one(self.tree, 'src/lib.rs', self.root / message.split()[0], run_agent=agent)
                self.assertEqual(len(calls), expected)

    def test_real_findings_are_retained_without_protocol_retry(self):
        result = self.result()
        result['rules'][0]['status'] = 'FAIL'
        returned = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                                     run_agent=self.agent(result))
        self.assertTrue(returned['findings'])

    def test_repair_receives_findings_and_permission_for_related_rust_changes(self):
        findings = [{'id': 'METHOD-001', 'path': 'src/lib.rs', 'evidence': '方法顺序交错'}]
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            self.assertNotIn('read-only', command)
            self.assertIn(json.dumps(findings, ensure_ascii=False), prompt)
            self.assertIn('不能仅因移动代码较多或需要修改关联文件而放弃', prompt)
            return self.agent(self.result())(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
                          run_agent=agent, repair_findings=findings)
        self.assertEqual(len(calls), 1)

    def test_style_edit_is_validated_against_this_call_snapshot(self):
        result = self.result()
        result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '文件头'}]
        returned = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs',
            run_agent=self.agent(result, lambda: (self.tree / 'src/lib.rs').write_text(
                '/// Value.\npub fn value() {}\n')))
        self.assertEqual(set(returned['changes']), {'src/lib.rs'})

    def test_manifest_edit_is_rejected_and_original_source_is_not_silently_rewritten(self):
        with self.assertRaisesRegex(ValueError, '非 Rust'):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=self.agent(
                self.result(), lambda: (self.tree / 'Cargo.toml').write_text('changed\n')))

    def test_interrupted_edits_are_validated_and_reused_on_resume(self):
        logs = self.root / 'logs'
        def interrupted(command, log, prompt, env):
            (self.tree / 'src/lib.rs').write_text('/// Value.\npub fn value() {}\n')
            Path(command[command.index('--output-last-message') + 1]).write_text('{broken')
            log.write_text('interrupted result')
            return subprocess.CompletedProcess(command, 0)
        with self.assertRaises(ValueError):
            engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=interrupted)
        result = self.result()
        result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '恢复文件头修复'}]
        returned = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=self.agent(result))
        self.assertEqual(set(returned['changes']), {'src/lib.rs'})
        self.assertEqual(len(list(logs.glob('*.before.json'))), 2)
        again = engine.review_one(self.tree, 'src/lib.rs', logs,
                                  run_agent=lambda *args: self.fail('有效结果不应重跑'))
        self.assertEqual(again['inputs'], returned['inputs'])

    def test_input_fingerprint_preserves_mode_changes(self):
        before = engine.fingerprint(self.tree, ['src/lib.rs'])
        (self.tree / 'src/lib.rs').chmod(0o755)
        self.assertNotEqual(before, engine.fingerprint(self.tree, ['src/lib.rs']))

    def test_omitted_change_is_corrected_against_original_snapshot(self):
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            if len(calls) == 1:
                (self.tree / 'src/lib.rs').write_text('/// Value.\npub fn value() {}\n')
            else:
                self.assertIn('报告校正', prompt)
                self.assertIn('src/lib.rs', prompt)
                result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '文件头'}]
            return self.agent(result)(command, log, prompt, env)
        returned = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(returned['changes']), {'src/lib.rs'})

    def test_missing_cross_file_read_is_corrected_without_fabricated_evidence(self):
        (self.tree / 'src/lib.rs').write_text('mod helper;\npub fn value() {}\n')
        (self.tree / 'src/helper.rs').write_text('pub fn helper() {}\n')
        calls = []
        def agent(command, log, prompt, env):
            calls.append(prompt)
            result = self.result()
            result['changed_paths'] = [{'path': 'src/helper.rs', 'change': 'MODIFIED', 'reason': '直接子模块文档'}]
            if len(calls) == 1:
                (self.tree / 'src/helper.rs').write_text('/// Helper.\npub fn helper() {}\n')
            else:
                self.assertIn('跨文件改动缺少读取记录', prompt)
                result['read_paths'].append('src/helper.rs')
            return self.agent(result)(command, log, prompt, env)
        returned = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)
        self.assertIn('src/helper.rs', returned['read_paths'])

    def test_cached_readonly_result_cannot_skip_later_fix(self):
        logs = self.root / 'logs'
        engine.review_one(self.tree, 'src/lib.rs', logs, mode='review', run_agent=self.agent(self.result()))
        calls = []
        def fix(*args):
            calls.append(True)
            return self.agent(self.result())(*args)
        engine.review_one(self.tree, 'src/lib.rs', logs, mode='fix', run_agent=fix)
        self.assertEqual(len(calls), 1)

    def corrected_task(self, logs):
        calls = []
        def agent(command, log, prompt, env):
            calls.append(True)
            result = self.result()
            if len(calls) == 1:
                (self.tree / 'src/lib.rs').write_text('/// Value.\npub fn value() {}\n')
            else:
                result['changed_paths'] = [{'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '文档'}]
            return self.agent(result)(command, log, prompt, env)
        engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=agent)

    def test_accepted_correction_closes_older_failed_snapshot(self):
        logs = self.root / 'logs'
        self.corrected_task(logs)
        (self.tree / 'src/lib.rs').write_text('/// Later context.\npub fn value() {}\n')
        result = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=self.agent(self.result()))
        self.assertEqual(result['changes'], {})

    def test_readonly_uses_current_snapshot_after_previous_fix_correction(self):
        logs = self.root / 'logs'
        self.corrected_task(logs)
        (self.tree / 'src/lib.rs').write_text('/// Later context.\npub fn value() {}\n')
        result = engine.review_one(self.tree, 'src/lib.rs', logs, mode='review', run_agent=self.agent(self.result()))
        self.assertEqual(result['changes'], {})

    def test_genuine_edit_during_readonly_is_still_rejected(self):
        with self.assertRaisesRegex(ValueError, '只读审查修改'):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', mode='review',
                run_agent=self.agent(self.result(), lambda: (self.tree / 'src/lib.rs').write_text('changed\n')))

    def dirty_helper(self):
        helper = self.tree / 'src/helper.rs'
        helper.write_text('pub fn helper() {}\n')
        self.git('add', 'src/helper.rs')
        self.git('commit', '-qm', 'helper')
        helper.write_text('/// Earlier change.\npub fn helper() {}\n')
        return helper

    def test_historical_claim_is_audited_without_retry_or_source_rewrite(self):
        helper = self.dirty_helper()
        original = helper.read_bytes()
        result = self.result()
        result['changed_paths'] = [
            {'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '本任务文档'},
            {'path': 'src/helper.rs', 'change': 'MODIFIED', 'reason': '历史文档'}]
        calls = []
        def agent(*args):
            calls.append(True)
            return self.agent(result, lambda: (self.tree / 'src/lib.rs').write_text(
                '/// Current change.\npub fn value() {}\n'))(*args)
        returned = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 1)
        self.assertEqual([item['path'] for item in returned['changed_paths']], ['src/lib.rs'])
        self.assertEqual(returned['report_adjustments'][0]['path'], 'src/helper.rs')
        self.assertEqual(helper.read_bytes(), original)
        raw = json.loads(Path(returned['result_path']).read_text())
        self.assertEqual(len(raw['changed_paths']), 2)

    def test_historical_claim_cannot_hide_unreported_actual_edit(self):
        self.dirty_helper()
        result = self.result()
        result['changed_paths'] = [{'path': 'src/helper.rs', 'change': 'MODIFIED', 'reason': '历史改动'}]
        calls = []
        def agent(*args):
            calls.append(True)
            edit = (lambda: (self.tree / 'src/lib.rs').write_text('/// Changed.\npub fn value() {}\n')) if len(calls) == 1 else None
            return self.agent(result, edit)(*args)
        with self.assertRaisesRegex(ValueError, '改动路径不符'):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 4)

    def test_report_correction_is_readonly_and_rejects_new_edits(self):
        calls = []
        def agent(command, log, prompt, env):
            calls.append(True)
            if len(calls) == 2:
                self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
            text = '/// First.\n' if len(calls) == 1 else '/// Changed again.\n'
            return self.agent(self.result(), lambda: (self.tree / 'src/lib.rs').write_text(
                text + 'pub fn value() {}\n'))(command, log, prompt, env)
        with self.assertRaisesRegex(ValueError, '报告校正修改了工作树'):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)

    def test_legacy_interrupted_task_keeps_baseline_when_dropping_historical_claims(self):
        self.dirty_helper()
        engine.install_inputs(self.tree)
        before = state.capture_state(self.tree)
        logs = self.root / 'logs'
        logs.mkdir()
        (logs / 'task-0001.before.json').write_text(json.dumps({
            'main_file': 'src/lib.rs', 'before': before, 'candidates': []}))
        (logs / 'task-0001.log').write_text('interrupted fix')
        (self.tree / 'src/lib.rs').write_text('/// Interrupted edit.\npub fn value() {}\n')
        result = self.result()
        result['changed_paths'] = [
            {'path': 'src/lib.rs', 'change': 'MODIFIED', 'reason': '中断遗留的文档'},
            {'path': 'src/helper.rs', 'change': 'MODIFIED', 'reason': 'HEAD 历史差异'}]
        accepted = engine.review_one(self.tree, 'src/lib.rs', logs, run_agent=self.agent(result))
        self.assertEqual(set(accepted['changes']), {'src/lib.rs'})
        self.assertEqual(accepted['report_adjustments'][0]['path'], 'src/helper.rs')
        reused = engine.review_one(self.tree, 'src/lib.rs', logs,
                                  run_agent=lambda *args: self.fail('有效恢复结果不应重跑'))
        self.assertEqual(reused['result_path'], accepted['result_path'])

    def test_invalid_surplus_path_is_not_silently_discarded(self):
        result = self.result()
        result['changed_paths'] = [{'path': '../outside.rs', 'change': 'MODIFIED', 'reason': '无效路径'}]
        with self.assertRaises(ValueError):
            engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=self.agent(result))

    def test_missing_reads_are_reported_together_and_corrected_in_one_readonly_pass(self):
        helpers = [f'src/helper_{index}.rs' for index in range(5)]
        (self.tree / 'src/lib.rs').write_text(''.join(f'mod helper_{index};\n' for index in range(5)))
        for path in helpers:
            (self.tree / path).write_text('pub fn helper() {}\n')
        calls = []
        def agent(command, log, prompt, env):
            calls.append(True)
            result = self.result()
            result['changed_paths'] = [
                {'path': path, 'change': 'MODIFIED', 'reason': '主文件直接子模块文档'} for path in helpers]
            if len(calls) == 1:
                for path in helpers:
                    (self.tree / path).write_text('/// Helper.\npub fn helper() {}\n')
            else:
                diagnostic = prompt.split('上次报告未通过实际差异核验：', 1)[1].split('\n', 1)[0]
                for path in helpers:
                    self.assertIn(path, diagnostic)
                    (self.tree / path).read_text()
                self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
                result['read_paths'] += helpers
            return self.agent(result)(command, log, prompt, env)
        accepted = engine.review_one(self.tree, 'src/lib.rs', self.root / 'logs', run_agent=agent)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(accepted['changes']), set(helpers))

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import rust_style_review_writeback as writeback
except ModuleNotFoundError:
    writeback = None


def git(tree, *args):
    return subprocess.run(['git', '-C', str(tree), *args], check=True,
                          capture_output=True).stdout


class WritebackTests(unittest.TestCase):
    def module_collision_fixture(self, require_companions=True):
        paths = ['derive/src/tests/mod.rs', 'derive/src/tests/compiler/mod.rs']
        companions = ['derive/src/tests.rs', 'derive/src/tests/compiler.rs', 'derive/src/lib.rs',
                      'derive/src/tests/parse.rs', 'derive/src/tests/parse/mod.rs']
        contents = {
            'derive/src/lib.rs': '#[cfg(test)]\nmod tests;\n',
            'derive/src/tests.rs': 'mod compiler;\nmod parse;\n',
            paths[0]: 'mod parse;\n',
            companions[1]: 'mod diagnostics_tests;\n',
            paths[1]: 'mod fingerprint_tests;\n',
            companions[3]: 'mod fields_tests;\n',
            companions[4]: 'mod declaration_tests;\n',
        }
        for path, data in contents.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(data)
        for path, data in zip(paths, ['mod compiler;\nmod parse;\n', 'mod type_path_tests;\n']):
            target = self.source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(data)
        def agent(command, log, prompt, env):
            tree = Path(command[command.index('-C') + 1])
            if require_companions:
                for companion in companions:
                    self.assertIn(companion, prompt)
            (tree / paths[0]).write_text('mod compiler;\nmod parse;\n')
            (tree / paths[1]).write_text('mod diagnostics_tests;\nmod fingerprint_tests;\nmod type_path_tests;\n')
            (tree / companions[4]).write_text('mod declaration_tests;\nmod fields_tests;\n')
            for path in [*companions[:2], companions[3]]:
                (tree / path).unlink()
            output = Path(command[command.index('--output-last-message') + 1])
            output.write_text(json.dumps({'conflicts': [
                {'path': path, 'resolution': 'merge', 'evidence': '合并两侧测试模块',
                 'module_evidence': '保留所有测试入口', 'reference_evidence': '只删除重复聚合入口',
                 'public_api_evidence': '不改变生产 API'} for path in paths],
                'changed_paths': [{'path': path, 'reason': '测试注册合并至唯一目录入口'}
                                  for path in [*paths, *companions[:2], *companions[3:]]], 'unresolved': []}))
            log.write_text('resolved module collision')
            return subprocess.CompletedProcess(command, 0)
        return paths, companions, agent

    def test_worker_module_collision_can_merge_approved_companion_entries(self):
        paths, companions, agent = self.module_collision_fixture()
        head, index = git(self.repo, 'rev-parse', 'HEAD'), git(self.repo, 'diff', '--cached', '--binary')
        result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime', paths,
            run_codex=agent, related_paths=set(paths + companions))
        self.assertEqual(result['conflict_paths'], [], result['unresolved'])
        for path in [*companions[:2], companions[3]]:
            self.assertFalse((self.repo / path).exists())
        self.assertEqual((self.repo / paths[1]).read_text(),
                         'mod diagnostics_tests;\nmod fingerprint_tests;\nmod type_path_tests;\n')
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(self.repo, 'diff', '--cached', '--binary'), index)

    def test_module_companion_scope_requires_explicit_approval(self):
        paths, companions, agent = self.module_collision_fixture(require_companions=False)
        result = self.call(paths, agent, merge=True)
        self.assertEqual(result['conflict_paths'], sorted(paths))
        self.assertIn('范围外', result['unresolved'][0]['reason'])
        self.assertTrue((self.repo / companions[0]).is_file())

    def test_module_scope_cannot_change_unrelated_approved_source(self):
        paths, companions, delegate = self.module_collision_fixture()
        unrelated = 'derive/src/unrelated.rs'
        (self.repo / unrelated).write_text('original\n')
        def agent(command, log, prompt, env):
            result = delegate(command, log, prompt, env)
            tree = Path(command[command.index('-C') + 1])
            (tree / unrelated).write_text('changed\n')
            return result
        result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime', paths,
            run_codex=agent, related_paths=set(paths + companions + [unrelated]))
        self.assertEqual(result['conflict_paths'], sorted(paths))
        self.assertIn('范围外', result['unresolved'][0]['reason'])
        self.assertEqual((self.repo / unrelated).read_text(), 'original\n')

    def test_module_group_preserves_concurrent_destination_edit(self):
        for selected_companions in (False, True):
            with self.subTest(selected_companions=selected_companions):
                paths, companions, delegate = self.module_collision_fixture()
                before = writeback._snapshot(self.repo)
                def agent(command, log, prompt, env):
                    result = delegate(command, log, prompt, env)
                    (self.repo / companions[0]).write_text('mod compiler;\nmod parse;\n// concurrent edit\n')
                    return result
                selected = paths + companions if selected_companions else paths
                result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime', selected,
                    run_codex=agent, related_paths=set(paths + companions))
                self.assertTrue(set(paths).issubset(result['conflict_paths']))
                self.assertIn('// concurrent edit', (self.repo / companions[0]).read_text())
                for path in [*paths, companions[1], *companions[3:]]:
                    self.assertEqual(writeback._snapshot(self.repo, [path])[path], before[path])

    def test_module_companion_at_repository_root_is_supported(self):
        (self.repo / 'module').mkdir()
        (self.repo / 'module.rs').write_text('// old entry\n')
        (self.repo / 'module/mod.rs').write_text('// directory entry\n')
        self.assertEqual(writeback._module_companions(self.repo, ['module/mod.rs'],
                         {'module/mod.rs', 'module.rs'}), {'module.rs'})

    def test_module_companion_changes_require_reasons_and_complete_resolution(self):
        for missing_reason in (True, False):
            with self.subTest(missing_reason=missing_reason):
                paths, companions, delegate = self.module_collision_fixture()
                before = writeback._snapshot(self.repo)
                def agent(command, log, prompt, env):
                    result = delegate(command, log, prompt, env)
                    output = Path(command[command.index('--output-last-message') + 1])
                    report = json.loads(output.read_text())
                    if missing_reason:
                        report['changed_paths'] = [x for x in report['changed_paths'] if x['path'] != companions[0]]
                    else:
                        report['conflicts'][0]['resolution'] = 'unresolved'
                        report['unresolved'] = [{'path': paths[0], 'reason': '入口尚未解决'}]
                    output.write_text(json.dumps(report))
                    return result
                result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime', paths,
                    run_codex=agent, related_paths=set(paths + companions))
                self.assertEqual(result['conflict_paths'], sorted(paths))
                self.assertEqual(writeback._snapshot(self.repo), before)

    def migration_fixture(self, path, content='use crate::Store;\n#[test]\nfn test_contract() { check(); }\n'):
        original = self.repo / path
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text(content)
        git(self.repo, 'add', path)
        git(self.repo, 'commit', '-qm', 'migration fixture')
        self.base = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.source = self.root / 'migration-source'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(self.source)], check=True)
        return original

    def test_delete_modify_conflict_allows_unique_approved_renamed_sibling(self):
        path, target = 'src/backend/android.rs', 'src/backend/android_backend.rs'
        original_code = ''.join(f'fn operation_{index}() {{ call_{index}(); }}\n' for index in range(30))
        original = self.migration_fixture(path, original_code)
        original.write_text(original_code + 'fn supervisor() {}\n')
        (self.source / path).unlink()
        (self.source / target).write_text(original_code + '// split module\n')
        # The approved target may already have been written by an earlier
        # partial merge, while the original delete/modify conflict remains.
        (self.repo / target).write_text((self.source / target).read_text())
        other = 'src/backend/duplicate.rs'
        (self.source / other).write_text(original_code)
        self.assertEqual(writeback._migration_companions(
            self.repo, self.source, self.base, [path], {path, target, other}), set())

        def agent(command, log, prompt, env):
            self.assertIn(target, prompt)
            self.assertNotIn(other, prompt)
            stage = Path(command[command.index('-C') + 1])
            (stage / path).unlink()
            (stage / target).write_text(original.read_text() + '// split module\n')
            output = Path(command[command.index('--output-last-message') + 1])
            output.write_text(json.dumps({'conflicts': [
                {'path': path, 'resolution': 'rename', 'evidence': 'Merged implementation into its new owner'}],
                'changed_paths': [{'path': target, 'reason': 'Preserve supervisor change'}],
                'unresolved': []}))
            return subprocess.CompletedProcess(command, 0)

        result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime',
                                           [path], run_codex=agent, related_paths={target})
        self.assertEqual(result['conflict_paths'], [])
        self.assertFalse(original.exists())
        self.assertIn('fn supervisor() {}', (self.repo / target).read_text())

    def test_conflicting_module_entry_allows_extracted_type_owner(self):
        entry = 'src/process_windows.rs'
        target = 'src/process_windows/native/process.rs'
        unrelated = 'src/process_windows/native/other.rs'
        code = 'mod native { struct Process; fn fixture() { old(); } }\n'
        ours = self.migration_fixture(entry, code)
        ours.write_text(code.replace('old()', 'new()'))
        (self.source / entry).write_text('mod native { mod process; }\n')
        (self.source / target).parent.mkdir(parents=True)
        (self.source / target).write_text('struct Process; fn fixture() { old(); }\n')
        (self.source / unrelated).write_text('struct Process;\n')
        allowed = writeback._migration_companions(
            self.repo, self.source, self.base, [entry], {entry, target, unrelated})
        self.assertEqual(allowed, {target})

        def agent(command, log, prompt, env):
            self.assertIn(target, prompt)
            self.assertNotIn(unrelated, prompt)
            stage = Path(command[command.index('-C') + 1])
            (stage / entry).write_text((self.source / entry).read_text())
            (stage / target).write_text('struct Process; fn fixture() { new(); }\n')
            output = Path(command[command.index('--output-last-message') + 1])
            output.write_text(json.dumps({'conflicts': [
                {'path': entry, 'resolution': 'merge', 'evidence': 'Use the extracted owner'}],
                'changed_paths': [{'path': target, 'reason': 'Preserve updated fixture'}],
                'unresolved': []}))
            return subprocess.CompletedProcess(command, 0)

        result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime',
                                           [entry, target], run_codex=agent, related_paths={unrelated})
        self.assertEqual(result['conflict_paths'], [])
        self.assertIn('new()', (self.repo / target).read_text())

    def test_deleted_module_entry_scope_follows_migrated_children_and_registrations(self):
        path = 'tests/store/mod.rs'
        self.migration_fixture(path)
        header = '// Shared copyright header\n' * 12
        baseline = {
            path: header + 'mod memory_tests;\nmod sqlite_tests;\n',
            'tests/store/memory_tests.rs': header + '#[test]\nfn memory_contract() { check(); }\n',
            'tests/store/sqlite_tests.rs': header + '#[test]\nfn sqlite_contract() { query(); }\n',
        }
        for name, data in baseline.items():
            (self.repo / name).write_text(data)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'module migration fixture')
        self.base = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.source = self.root / 'entry-source'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(self.source)], check=True)
        # Only the entry remains conflicted on resume. Child migrations and a
        # separate main.rs entry have already been accepted from earlier workers.
        for name, data in baseline.items():
            (self.source / name).write_text(data)
            (self.repo / name).unlink()
        (self.source / path).write_text(header + 'mod memory_tests;\n')
        companions = {
            'tests/store/main.rs': header + 'mod outbox_tests;\n',
            'tests/store/outbox_tests.rs': header + '#[test]\nfn outbox_contract() { notify(); }\n',
            'tests/store_tests.rs': header + 'mod memory_tests;\nmod sqlite_tests;\n',
            'tests/store_tests/memory_tests.rs': baseline['tests/store/memory_tests.rs'],
            'tests/store_tests/sqlite_tests.rs': baseline['tests/store/sqlite_tests.rs'],
        }
        for name, data in companions.items():
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(data)
        unrelated = 'src/unrelated/mod.rs'
        (self.repo / unrelated).parent.mkdir(parents=True)
        (self.repo / unrelated).write_text(header + 'mod unrelated;\n')
        approved = set(baseline) | set(companions) | {unrelated}
        expected = set(companions) | (set(baseline) - {path})
        found = writeback._migration_companions(self.repo, self.source, self.base, [path], approved)
        self.assertEqual(found, expected)
        def agent(command, log, prompt, env):
            stage = Path(command[command.index('-C') + 1])
            # Keep the two already active targets and the deletion of mod.rs,
            # while retaining all registrations in their own directories.
            entry = 'tests/store_tests.rs'
            (stage / entry).write_text(companions[entry] + '// merged registration evidence\n')
            output = Path(command[command.index('--output-last-message') + 1])
            output.write_text(json.dumps({'conflicts': [
                {'path': path, 'resolution': 'rename', 'evidence': '入口已迁移且子测试仍已注册'}],
                'changed_paths': [{'path': entry, 'reason': '核对并保留迁移后的所有注册'}],
                'unresolved': []}))
            return subprocess.CompletedProcess(command, 0)
        result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime',
            [path], run_codex=agent, related_paths=approved)
        self.assertEqual(result['conflict_paths'], [], result['unresolved'])
        self.assertEqual(set(result['module_context_paths']), expected)
        self.assertFalse((self.repo / path).exists())
        self.assertIn('merged registration evidence', (self.repo / 'tests/store_tests.rs').read_text())

    def migration_agent(self, path, target, remove):
        def resolve(command, log, prompt, env):
            tree = Path(command[command.index('-C') + 1])
            self.assertTrue((tree / target).is_file())
            if remove:
                (tree / path).unlink()
            output = Path(command[command.index('--output-last-message') + 1])
            output.write_text(json.dumps({
                'conflicts': [{'path': path, 'resolution': 'rename',
                    'evidence': '三方版本和迁移目标支持保留旧路径删除',
                    'module_evidence': '迁移目标已由测试入口发现',
                    'reference_evidence': f'全部测试保留在 {target}',
                    'public_api_evidence': '外部集成测试继续使用公共 API'}],
                'changed_paths': [{'path': path, 'reason': '保留已完成的迁移'}] if remove else [],
                'unresolved': []}))
            log.write_text('migration resolved')
            return subprocess.CompletedProcess(command, 0)
        return resolve

    def test_migration_target_can_receive_other_workers_changes_on_resume(self):
        path, target = 'tests/store/sqlite_tests.rs', 'tests/store_tests/sqlite_tests.rs'
        original = self.migration_fixture(path)
        baseline = original.read_text()
        original.write_text(baseline + '// another worker preserved this scenario\n')
        (self.source / path).unlink()
        (self.source / target).parent.mkdir(parents=True)
        (self.source / target).write_text(baseline.replace('crate::Store', 'qubit_task::Store'))
        entry = 'tests/store_tests.rs'
        (self.source / entry).write_text('mod sqlite_tests;\n')
        # A previous attempt has already applied the safe migration target/entry.
        (self.repo / target).parent.mkdir(parents=True)
        (self.repo / target).write_bytes((self.source / target).read_bytes())
        (self.repo / entry).write_bytes((self.source / entry).read_bytes())
        expected = (self.repo / target).read_text() + '// another worker preserved this scenario\n'
        def agent(command, log, prompt, env):
            delegate = self.migration_agent(path, target, True)
            tree = Path(command[command.index('-C') + 1])
            (tree / target).write_text(expected)
            result = delegate(command, log, prompt, env)
            output = Path(command[command.index('--output-last-message') + 1])
            report = json.loads(output.read_text())
            report['changed_paths'].append({'path': target, 'reason': '保留旧路径对侧新增测试场景'})
            output.write_text(json.dumps(report))
            return result
        result = writeback.merge_into_tree(self.repo, self.source, self.base, self.root / 'runtime',
            [path], run_codex=agent, related_paths={path, target, entry})
        self.assertEqual(result['conflict_paths'], [], result['unresolved'])
        self.assertFalse(original.exists())
        self.assertEqual((self.repo / target).read_text(), expected)

    def test_rs_task_migration_delete_modify_resolution_is_applied(self):
        path, target = 'tests/store/sqlite_tests.rs', 'tests/sqlite_store_tests.rs'
        original = self.migration_fixture(path)
        migrated = original.read_text().replace('crate::Store', 'qubit_task::Store')
        original.write_text(migrated)
        (self.source / path).unlink()
        (self.source / target).write_text(migrated)
        head, index = git(self.repo, 'rev-parse', 'HEAD'), git(self.repo, 'diff', '--cached', '--binary')
        result = self.call([path, target], self.migration_agent(path, target, True), merge=True)
        self.assertEqual(result['conflict_paths'], [], result['unresolved'])
        self.assertFalse(original.exists())
        self.assertEqual((self.repo / target).read_text(), migrated)
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(self.repo, 'diff', '--cached', '--binary'), index)

    def test_rs_web_migration_modify_delete_resolution_keeps_deleted_path(self):
        path, target = 'tests/config_options_tests.rs', 'tests/config/configured_web_tests.rs'
        original = self.migration_fixture(path)
        migrated = original.read_text().replace('crate::Store', 'qubit_web::Store')
        original.unlink()
        (self.repo / target).parent.mkdir(parents=True)
        (self.repo / target).write_text(migrated)
        (self.source / path).write_text(migrated)
        result = self.call([path], self.migration_agent(path, target, False), merge=True)
        self.assertEqual(result['conflict_paths'], [], result['unresolved'])
        self.assertFalse(original.exists())
        self.assertEqual((self.repo / target).read_text(), migrated)
        self.assertEqual(result['applied_paths'], [], '已经删除的旧路径应作为成功的无操作处理')

    def test_schema_success_actions_are_supported_by_conflict_receiver(self):
        statuses = json.loads(writeback.SCHEMA.read_text())['properties']['conflicts']['items']['properties']['resolution']['enum']
        for action in statuses:
            with self.subTest(action=action):
                self.conflict()
                def resolve(command, log, prompt, env):
                    delegate = self.agent(None if action in ('keep', 'unresolved') else
                                          lambda tree: (tree / 'a.rs').write_text('combined\n'),
                                          unresolved=action == 'unresolved')
                    result = delegate(command, log, prompt, env)
                    output = Path(command[command.index('--output-last-message') + 1])
                    data = json.loads(output.read_text())
                    data['conflicts'][0]['resolution'] = action
                    output.write_text(json.dumps(data))
                    return result
                result = self.call(['a.rs'], resolve)
                self.assertEqual(result['conflict_paths'], ['a.rs'] if action == 'unresolved' else [])
                expected = 'ours\n' if action in ('keep', 'unresolved') else 'combined\n'
                self.assertEqual((self.repo / 'a.rs').read_text(), expected)

    def test_unknown_resolution_reports_protocol_error_instead_of_original_conflict(self):
        self.conflict()
        delegate = self.agent(lambda tree: (tree / 'a.rs').write_text('combined\n'))
        def resolve(command, log, prompt, env):
            result = delegate(command, log, prompt, env)
            output = Path(command[command.index('--output-last-message') + 1])
            data = json.loads(output.read_text())
            data['conflicts'][0]['resolution'] = 'renmae'
            output.write_text(json.dumps(data))
            return result
        result = self.call(['a.rs'], resolve)
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertIn('renmae', result['unresolved'][0]['reason'])
        self.assertIn('resolution', result['unresolved'][0]['reason'])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'ours\n')

    def test_rename_resolution_cannot_modify_unapproved_target(self):
        self.conflict()
        delegate = self.agent(lambda tree: (tree / 'unapproved.rs').write_text('moved\n'))
        def resolve(command, log, prompt, env):
            result = delegate(command, log, prompt, env)
            output = Path(command[command.index('--output-last-message') + 1])
            data = json.loads(output.read_text())
            data['conflicts'][0]['resolution'] = 'rename'
            output.write_text(json.dumps(data))
            return result
        result = self.call(['a.rs'], resolve)
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertIn('范围外', result['unresolved'][0]['reason'])
        self.assertFalse((self.repo / 'unapproved.rs').exists())

    def test_focused_fallback_materializes_both_conflicts_and_keeps_journals(self):
        self.conflict()
        (self.repo / 'b.rs').write_text('ours b\n')
        (self.source / 'b.rs').write_text('theirs b\n')
        calls = []

        def agent(command, log, prompt, env):
            tree = Path(command[command.index('-C') + 1])
            output = Path(command[command.index('--output-last-message') + 1])
            focused = output.parent.name.startswith('focused-')
            paths = (['a.rs'] if output.parent.name == 'focused-001' else ['b.rs']) if focused else ['a.rs', 'b.rs']
            calls.append(paths)
            if focused:
                self.assertIn(str(output.parent.parent / 'conflicts'), prompt)
                (tree / paths[0]).write_text('merged ' + paths[0] + '\n')
            output.write_text(json.dumps({
                'conflicts': [{'path': p, 'resolution': 'merge' if focused else 'unresolved',
                               'evidence': 'checked both versions'} for p in paths],
                'changed_paths': [],
                'unresolved': [] if focused else [{'path': p, 'reason': 'batch unfinished'} for p in paths]}))
            log.write_text('focused test')
            return subprocess.CompletedProcess(command, 0)

        result = self.call(['a.rs', 'b.rs'], agent)
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual(calls, [['a.rs', 'b.rs'], ['a.rs'], ['b.rs']])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'merged a.rs\n')
        self.assertEqual((self.repo / 'b.rs').read_text(), 'merged b.rs\n')
        self.assertTrue((Path(result['artifacts']) / 'agent-result.json').is_file())
        self.assertTrue((Path(result['artifacts']) / 'focused-002/agent-result.json').is_file())

    def test_unchanged_unresolved_batch_gets_finite_focused_attempts(self):
        from unittest.mock import patch
        directory = self.root / 'focused'
        directory.mkdir()
        conflicts = {'a.rs': 'overlap', 'b.rs': 'overlap'}
        calls = []

        def attempt(tree, artifacts, pending, *args, **kwargs):
            calls.append(set(pending))
            if len(pending) > 1:
                return {}, None, [], dict(pending)
            path = next(iter(pending))
            return {path: {'exists': False}}, None, [], {}

        with patch.object(writeback, '_resolve_once', side_effect=attempt):
            result = writeback._resolve(self.repo, directory, conflicts, object(), None, None)
        self.assertEqual(calls, [{'a.rs', 'b.rs'}, {'a.rs'}, {'b.rs'}])
        self.assertEqual(set(result[0]), set(conflicts))
        self.assertEqual(result[3], {})

    def test_focused_unresolved_attempts_are_finite(self):
        from unittest.mock import patch
        directory = self.root / 'focused-unresolved'
        directory.mkdir()
        conflicts = {'a.rs': 'overlap', 'b.rs': 'overlap'}
        with patch.object(writeback, '_resolve_once', return_value=(
                {}, None, [], dict(conflicts))) as attempt:
            result = writeback._resolve(self.repo, directory, conflicts, object(), None, None)
        self.assertEqual(attempt.call_count, 3)
        self.assertEqual(result[0], {})
        self.assertEqual(set(result[3]), set(conflicts))

    def test_coupled_focused_edits_are_not_published_with_remaining_conflicts(self):
        from unittest.mock import patch
        directory = self.root / 'focused-coupled'
        directory.mkdir()
        conflicts = {'a.rs': 'overlap', 'b.rs': 'overlap'}
        with patch.object(writeback, '_resolve_once', side_effect=[
                ({}, None, [], dict(conflicts)),
                ({'a.rs': {'exists': False}, 'companion.rs': {'exists': False}}, None, [], {}),
                ({}, None, [], {'b.rs': 'needs judgment'})]):
            result = writeback._resolve(self.repo, directory, conflicts, object(), None, None,
                                       {'companion.rs'})
        self.assertEqual(result[0], {})
        self.assertIn('仍有未解决项', result[1])

    def setUp(self):
        self.assertIsNotNone(writeback, '三方合并与回写模块尚未实现')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        (self.repo / 'a.rs').write_text('a\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')
        (self.repo / 'b.rs').write_text('b\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.source = self.root / 'source'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(self.source)], check=True)

    def call(self, paths, callback=None, merge=False, validate=None):
        function = writeback.merge_into_tree if merge else writeback.write_back
        return function(self.repo, self.source, self.base, self.root / 'runtime', paths,
                        run_codex=callback, validate=validate)

    def test_filesystem_baseline_preserves_dirty_snapshot_inputs_and_new_original_edits(self):
        baseline = self.root / 'baseline'
        baseline.mkdir()
        (baseline / 'a.rs').write_text('dirty\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')
        (self.source / 'a.rs').write_text('dirty\nb\nc\nd\ne\nf\ng\nh\ni\nJ\n')
        (self.repo / 'a.rs').write_text('dirty\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')
        git(self.repo, 'add', 'a.rs')
        staged = git(self.repo, 'diff', '--cached', '--binary')
        (self.repo / 'a.rs').write_text('dirty\nB\nc\nd\ne\nf\ng\nh\ni\nj\n')
        result = writeback.write_back(self.repo, self.source, None, self.root / 'runtime',
                                     ['a.rs'], run_codex=None, base_tree=baseline)
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'dirty\nB\nc\nd\ne\nf\ng\nh\ni\nJ\n')
        self.assertEqual(git(self.repo, 'diff', '--cached', '--binary'), staged)

    def test_context_diagnostic_does_not_invalidate_resolved_conflicts(self):
        self.conflict()
        delegate = self.agent(lambda tree: (tree / 'a.rs').write_text('both\n'))
        def agent(command, log, prompt, env):
            result = delegate(command, log, prompt, env)
            output = Path(command[command.index('--output-last-message') + 1])
            data = json.loads(output.read_text())
            data['unresolved'] = [{'path': 'b.rs', 'reason': 'duplicate module'}]
            output.write_text(json.dumps(data))
            return result
        result = writeback.merge_into_tree(self.repo, self.source, self.base,
            self.root / 'runtime', ['a.rs'], run_codex=agent, defer_context_findings=True)
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'both\n')
        self.assertEqual(result['context_findings'][0]['path'], 'b.rs')
        self.conflict()
        result = self.call(['a.rs'], agent)
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'ours\n')

    def test_validation_rejection_preserves_destination(self):
        (self.source / 'a.rs').write_text('bad syntax\n')
        result = self.call(['a.rs'], validate=lambda tree, paths: {'ok': False, 'reason': 'syntax'})
        self.assertEqual(result['applied_paths'], [])
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertEqual(result['validation'], {'ok': False, 'reason': 'syntax'})
        self.assertEqual((self.repo / 'a.rs').read_text(), 'a\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')

    def test_readonly_validation_may_refresh_index_cache_without_changing_staging(self):
        (self.source / 'a.rs').write_text('A\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')
        def validate(tree, paths):
            git(tree, 'status', '--short')
            git(tree, 'update-index', '--index-version', '4')
            return {'ok': True}
        result = self.call(['a.rs'], validate=validate)
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual(result['applied_paths'], ['a.rs'])

    def test_validation_sees_final_three_way_combination(self):
        (self.repo / 'a.rs').write_text('A\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')
        (self.source / 'a.rs').write_text('a\nb\nc\nd\ne\nf\ng\nh\ni\nJ\n')
        calls = []
        def validate(tree, paths):
            calls.append((Path(tree), set(paths)))
            self.assertEqual((Path(tree) / 'a.rs').read_text(), 'A\nb\nc\nd\ne\nf\ng\nh\ni\nJ\n')
            return {'ok': True}
        result = self.call(['a.rs'], merge=True, validate=validate)
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], {'a.rs'})
        self.assertNotEqual(calls[0][0], self.repo)

    def test_validation_sees_agent_resolution_and_excludes_unresolved(self):
        self.conflict()
        (self.source / 'b.rs').write_text('B\n')
        observed = []
        def validate(tree, paths):
            observed.append(set(paths))
            self.assertEqual((Path(tree) / 'b.rs').read_text(), 'B\n')
            return {'ok': True}
        result = self.call(['a.rs', 'b.rs'], self.agent(unresolved=True), validate=validate)
        self.assertEqual(observed, [{'b.rs'}])
        self.assertEqual(result['applied_paths'], ['b.rs'])
        def resolved(tree, paths):
            self.assertEqual((Path(tree) / 'a.rs').read_text(), 'both\n')
            return {'ok': True}
        result = self.call(['a.rs'], self.agent(lambda tree: (tree / 'a.rs').write_text('both\n')),
                           validate=resolved)
        self.assertEqual(result['conflict_paths'], [])

    def test_validation_cannot_modify_tree_or_index(self):
        (self.source / 'a.rs').write_text('style\n')
        for mutate in ('tree', 'index', 'head', 'directory'):
            with self.subTest(mutate=mutate):
                def validate(tree, paths):
                    if mutate == 'tree':
                        (Path(tree) / 'a.rs').write_text('tampered\n')
                    elif mutate == 'index':
                        git(tree, 'update-index', '--skip-worktree', 'b.rs')
                    elif mutate == 'head':
                        git(tree, 'symbolic-ref', 'HEAD', 'refs/heads/missing')
                    else:
                        (Path(tree) / 'empty').mkdir()
                    return {'ok': True}
                result = self.call(['a.rs'], validate=validate)
                self.assertEqual(result['applied_paths'], [])
                self.assertEqual(result['conflict_paths'], ['a.rs'])
                self.assertFalse(result['validation']['ok'])
                self.assertEqual((self.repo / 'a.rs').read_text(), 'a\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')

    def test_validation_cannot_clear_planned_paths_to_bypass_rejection(self):
        (self.source / 'a.rs').write_text('style\n')
        def validate(tree, paths):
            paths.clear()
            return {'ok': False}
        result = self.call(['a.rs'], validate=validate)
        self.assertEqual(result['applied_paths'], [])
        self.assertEqual(result['conflict_paths'], ['a.rs'])

    def agent(self, change=None, unresolved=False):
        def resolve(command, log, prompt, env):
            tree = Path(command[command.index('-C') + 1])
            self.assertNotEqual(tree, self.repo)
            self.assertIn('保留', prompt)
            if change:
                change(tree)
            output = Path(command[command.index('--output-last-message') + 1])
            output.write_text(json.dumps({
                'conflicts': [{'path': 'a.rs', 'resolution': 'unresolved' if unresolved else 'merge',
                               'evidence': '保留原有功能和风格修改', 'module_evidence': '',
                               'reference_evidence': '', 'public_api_evidence': ''}],
                'changed_paths': [], 'unresolved': [{'path': 'a.rs', 'reason': '需要判断'}] if unresolved else []}))
            log.write_text('agent evidence')
            return subprocess.CompletedProcess(command, 0)
        return resolve

    def conflict(self):
        (self.repo / 'a.rs').write_text('ours\n')
        (self.source / 'a.rs').write_text('theirs\n')

    def test_head_staged_unstaged_untracked_and_index_are_preserved(self):
        (self.repo / 'a.rs').write_text('A\nb\nc\nd\ne\nf\ng\nh\ni\nj\n')
        git(self.repo, 'add', 'a.rs')
        git(self.repo, 'commit', '-qm', 'advance')
        (self.repo / 'a.rs').write_text('A\nb\nc\nd\nE\nf\ng\nh\ni\nj\n')
        git(self.repo, 'add', 'a.rs')
        (self.repo / 'local.rs').write_text('local\n')
        (self.repo / 'b.rs').write_text('unstaged\n')
        (self.source / 'a.rs').write_text('a\nb\nc\nd\ne\nf\ng\nh\ni\nJ\n')
        index = git(self.repo, 'diff', '--cached', '--binary')
        head = git(self.repo, 'rev-parse', 'HEAD')
        result = self.call(['a.rs'])
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'A\nb\nc\nd\nE\nf\ng\nh\ni\nJ\n')
        self.assertEqual(git(self.repo, 'diff', '--cached', '--binary'), index)
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual((self.repo / 'local.rs').read_text(), 'local\n')
        self.assertEqual((self.repo / 'b.rs').read_text(), 'unstaged\n')

    def test_agent_resolves_only_in_stage_and_retains_evidence(self):
        self.conflict()
        result = self.call(['a.rs'], self.agent(lambda tree: (tree / 'a.rs').write_text('both\n')))
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'both\n')
        self.assertTrue(Path(result['tree']).is_dir())
        self.assertTrue(list(Path(result['artifacts']).rglob('base.bin')))

    def test_agent_build_artifacts_are_outside_snapshot_scope(self):
        self.conflict()

        def agent(command, log, prompt, env):
            tree = Path(command[command.index('-C') + 1])
            target = Path(env['CARGO_TARGET_DIR'])
            self.assertFalse(target.is_relative_to(tree))
            (target / 'debug').mkdir(parents=True)
            (target / 'debug' / 'generated-artifact').write_text('cargo output')
            return self.agent(lambda stage: (stage / 'a.rs').write_text('both\n'))(
                command, log, prompt, env)

        result = self.call(['a.rs'], agent)
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'both\n')

    def test_unresolved_conflict_keeps_live_ours_and_applies_safe_file(self):
        self.conflict()
        (self.source / 'b.rs').write_text('B\n')
        result = self.call(['a.rs', 'b.rs'], self.agent(unresolved=True))
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertEqual(result['applied_paths'], ['b.rs'])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'ours\n')
        self.assertEqual((self.repo / 'b.rs').read_text(), 'B\n')
        self.assertIn('需要判断', result['unresolved'][0]['reason'])

    def test_conflict_agent_receives_merge_candidate_diffs_and_source_context(self):
        self.conflict()
        (self.source / 'source_only.rs').write_text('pub struct Migrated;\n')
        def agent(command, log, prompt, env):
            self.assertIn(str(self.source), prompt)
            self.assertIn('只读', prompt)
            directory = log.parent
            evidence = next((directory / 'conflicts').iterdir())
            self.assertIn(b'<<<<<<< integration', (evidence / 'merged.bin').read_bytes())
            self.assertIn(b'+ours', (evidence / 'ours.diff').read_bytes())
            self.assertIn(b'+theirs', (evidence / 'theirs.diff').read_bytes())
            return self.agent(lambda tree: (tree / 'a.rs').write_text('both\n'))(
                command, log, prompt, env)
        result = self.call(['a.rs'], agent)
        self.assertEqual(result['conflict_paths'], [], result['unresolved'])
        self.assertFalse((self.repo / 'source_only.rs').exists())

    def test_concurrent_live_edit_is_not_overwritten(self):
        self.conflict()
        (self.source / 'b.rs').write_text('B\n')
        def change(tree):
            (tree / 'a.rs').write_text('both\n')
            (self.repo / 'b.rs').write_text('concurrent\n')
        result = self.call(['a.rs', 'b.rs'], self.agent(change))
        self.assertIn('b.rs', result['conflict_paths'])
        self.assertEqual((self.repo / 'b.rs').read_text(), 'concurrent\n')

    def test_agent_out_of_scope_change_is_rejected(self):
        self.conflict()
        def change(tree):
            (tree / 'a.rs').write_text('both\n')
            (tree / 'b.rs').write_text('bad\n')
        result = self.call(['a.rs'], self.agent(change))
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'ours\n')
        self.assertEqual((self.repo / 'b.rs').read_text(), 'b\n')

    def test_agent_unresolved_record_for_unknown_path_is_rejected(self):
        self.conflict()
        resolver = self.agent(lambda tree: (tree / 'a.rs').write_text('both\n'))
        def invalid(command, log, prompt, env):
            outcome = resolver(command, log, prompt, env)
            output = Path(command[command.index('--output-last-message') + 1])
            response = json.loads(output.read_text())
            response['unresolved'] = [{'path': '../outside', 'reason': 'bad path'}]
            output.write_text(json.dumps(response))
            return outcome
        result = self.call(['a.rs'], invalid)
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'ours\n')

    def test_ignored_build_outputs_are_not_copied_to_stage(self):
        self.conflict()
        (self.repo / '.gitignore').write_text('target/\n')
        (self.repo / 'target').mkdir()
        (self.repo / 'target/cache').write_text('disposable\n')
        def change(tree):
            self.assertFalse((tree / 'target/cache').exists())
            (tree / 'a.rs').write_text('both\n')
        self.assertEqual(self.call(['a.rs'], self.agent(change))['conflict_paths'], [])

    def test_isolated_tree_has_clean_index_at_destination_head(self):
        self.conflict()
        def change(tree):
            self.assertEqual(git(tree, 'diff', '--cached', '--binary'), b'')
            (tree / 'a.rs').write_text('both\n')
        self.assertEqual(self.call(['a.rs'], self.agent(change))['conflict_paths'], [])

    def test_agent_failure_and_remaining_markers_do_not_reach_live_tree(self):
        self.conflict()
        def failed(command, log, prompt, env):
            return subprocess.CompletedProcess(command, 1)
        self.assertEqual(self.call(['a.rs'], failed)['conflict_paths'], ['a.rs'])
        marker = self.agent(lambda tree: (tree / 'a.rs').write_text('<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n'))
        self.assertEqual(self.call(['a.rs'], marker)['conflict_paths'], ['a.rs'])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'ours\n')

    def test_agent_index_flag_change_is_rejected(self):
        self.conflict()
        def change(tree):
            (tree / 'a.rs').write_text('both\n')
            git(tree, 'update-index', '--skip-worktree', 'b.rs')
        result = self.call(['a.rs'], self.agent(change))
        self.assertEqual(result['conflict_paths'], ['a.rs'])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'ours\n')
        self.assertNotIn(b'S b.rs', git(self.repo, 'ls-files', '-v'))

    def test_concurrent_parent_symlink_does_not_redirect_write(self):
        self.conflict()
        (self.repo / 'newdir').mkdir()
        (self.source / 'newdir').mkdir()
        (self.source / 'newdir/new.rs').write_text('new\n')
        outside = self.root / 'outside'
        outside.mkdir()
        def change(tree):
            (tree / 'a.rs').write_text('both\n')
            (self.repo / 'newdir').rmdir()
            (self.repo / 'newdir').symlink_to(outside, target_is_directory=True)
        result = self.call(['a.rs', 'newdir/new.rs'], self.agent(change))
        self.assertIn('newdir/new.rs', result['conflict_paths'])
        self.assertFalse((outside / 'new.rs').exists())

    def test_mode_and_content_changes_merge_independently(self):
        os.chmod(self.repo / 'a.rs', 0o755)
        (self.source / 'a.rs').write_text('style\n')
        result = self.call(['a.rs'])
        self.assertEqual(result['conflict_paths'], [])
        self.assertEqual((self.repo / 'a.rs').read_text(), 'style\n')
        self.assertTrue((self.repo / 'a.rs').stat().st_mode & 0o111)

    def test_add_delete_and_mode_in_worker_merge(self):
        (self.source / 'new.rs').write_text('new\n')
        (self.source / 'b.rs').unlink()
        os.chmod(self.source / 'a.rs', 0o755)
        result = self.call(['new.rs', 'b.rs', 'a.rs'], merge=True)
        self.assertEqual(result['conflict_paths'], [])
        self.assertFalse((self.repo / 'b.rs').exists())
        self.assertEqual((self.repo / 'new.rs').read_text(), 'new\n')
        self.assertTrue((self.repo / 'a.rs').stat().st_mode & 0o111)

    def test_delete_modify_and_add_add_are_conflicts(self):
        (self.source / 'a.rs').unlink()
        (self.repo / 'a.rs').write_text('ours\n')
        (self.source / 'new.rs').write_text('theirs\n')
        (self.repo / 'new.rs').write_text('ours\n')
        self.assertEqual(self.call(['a.rs', 'new.rs'])['conflict_paths'], ['a.rs', 'new.rs'])

    def test_traversal_and_symlink_are_rejected(self):
        with self.assertRaises(ValueError):
            self.call(['../outside'])
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'secret.rs').write_text('secret\n')
        (self.repo / 'link').symlink_to(outside, target_is_directory=True)
        (self.source / 'link').mkdir()
        (self.source / 'link/secret.rs').write_text('bad\n')
        result = self.call(['link/secret.rs'])
        self.assertEqual(result['conflict_paths'], ['link/secret.rs'])
        self.assertEqual((outside / 'secret.rs').read_text(), 'secret\n')


if __name__ == '__main__':
    unittest.main()

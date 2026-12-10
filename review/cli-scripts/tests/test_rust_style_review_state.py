import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('rust_style_review_state', SCRIPTS / 'rust_style_review_state.py')
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


def git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors='replace'))
    return result.stdout


class ReviewStateTests(unittest.TestCase):
    def test_repository_scope_accepts_normal_project_paths_only_when_opted_in(self):
        changes = {path: {'change': action} for path, action in [
            ('src/a.rs', 'DELETED'), ('other/src/a.rs', 'ADDED'),
            ('Cargo.toml', 'MODIFIED'), ('Cargo.lock', 'MODIFIED'),
            ('docs/old.md', 'MOVED_FROM'), ('docs/new.md', 'MOVED_TO')]}
        result = {'read_paths': list(changes), 'changed_paths': [
            {'path': path, 'reason': '同步本次风格修正的项目结构'} for path in changes]}
        with self.assertRaises(ValueError):
            state.validate_style_paths(changes)
        with self.assertRaises(ValueError):
            state.validate_scope('src/a.rs', changes, result, self.repo, self.repo / 'src')
        state.validate_style_paths(changes, repository_scope=True)
        state.validate_scope('src/a.rs', changes, result, self.repo, self.repo / 'src',
                             repository_scope=True)
        for path in ('.codex/input.md', '../escape.md', '.git/config', 'ignored.md', 'linked.md'):
            with self.subTest(path=path):
                (self.repo / '.gitignore').write_text('ignored.md\n')
                if path == 'linked.md':
                    (self.repo / path).symlink_to(self.repo / 'src/a.rs')
                with self.assertRaises(ValueError):
                    state.validate_scope('src/a.rs', {path: {'change': 'MODIFIED'}},
                        {'read_paths': [path], 'changed_paths': [{'path': path, 'reason': '理由'}]},
                        self.repo, self.repo, repository_scope=True)
        with self.assertRaisesRegex(ValueError, '缺少读取记录'):
            state.validate_scope('src/a.rs', {'docs/old.md': {'change': 'DELETED'}},
                {'read_paths': ['src/a.rs'], 'changed_paths': [
                    {'path': 'docs/old.md', 'reason': '删除旧文档'}]}, self.repo, self.repo,
                repository_scope=True)

    def test_fixture_scope_allows_only_declared_in_repository_dependency_source(self):
        fixture = self.repo / 'tests/fixtures/provider'
        fixture.mkdir(parents=True)
        (self.repo / 'Cargo.toml').write_text('[package]\nname="example"\nversion="0.1.0"\n')
        manifest = fixture / 'Cargo.toml'
        manifest.write_text('[package]\nname="fixture"\nversion="0.1.0"\n'
                            '[dependencies]\nexample={path="../../.."}\n')
        path = 'src/a.rs'
        changes = {path: {'change': 'MODIFIED'}}
        result = {'read_paths': [path], 'changed_paths': [{'path': path, 'reason': '修正 fixture 实现的 trait 声明'}]}
        state.validate_scope('tests/fixtures/provider/src/lib.rs', changes, result, self.repo, fixture)
        with self.assertRaisesRegex(ValueError, '缺少读取记录'):
            state.validate_scope('tests/fixtures/provider/src/lib.rs', changes,
                dict(result, read_paths=[]), self.repo, fixture)
        for rejected in ('other/src/a.rs', 'tests/unrelated.rs'):
            with self.subTest(path=rejected), self.assertRaisesRegex(ValueError, '不属于当前 crate'):
                state.validate_scope('tests/fixtures/provider/src/lib.rs', {rejected: {'change': 'MODIFIED'}},
                    {'read_paths': [rejected], 'changed_paths': [{'path': rejected, 'reason': '无关改动'}]},
                    self.repo, fixture)
        manifest.write_text('[package]\nname="fixture"\nversion="0.1.0"\n')
        with self.assertRaisesRegex(ValueError, '不属于当前 crate'):
            state.validate_scope('tests/fixtures/provider/src/lib.rs', changes, result, self.repo, fixture)

    def test_deferred_ui_snapshot_does_not_relax_error_contract_or_source_checks(self):
        main = 'tests/ui/fail.rs'
        source = self.repo / main
        source.parent.mkdir(parents=True)
        original = 'fn main() { invalid(); }\n'
        diagnostic = source.with_suffix('.stderr')
        source.write_text(original)
        baseline = 'error: invalid\n --> tests/ui/fail.rs:1:13\n  |\n1 | fn main() { invalid(); }\n  |             ^^^^^^^\n'
        diagnostic.write_text(baseline)
        git(self.repo, 'add', 'tests')
        git(self.repo, 'commit', '-qm', 'UI fixture')
        repaired = baseline.replace(':1:13', ':2:13').replace('1 |', '2 |')
        for case in ('changed error', 'wrong line', 'unchanged source'):
            with self.subTest(case=case):
                source.write_text(original if case == 'unchanged source' else '// header\n' + original)
                value = repaired.replace('error: invalid', 'error: different') if case == 'changed error' else repaired
                if case == 'wrong line':
                    value = value.replace(':2:13', ':3:13')
                diagnostic.write_text(value)
                changes = {'tests/ui/fail.stderr': {'change': 'MODIFIED'}}
                with self.assertRaisesRegex(ValueError, '非 Rust|配套'):
                    state.validate_style_paths(changes, tree=self.repo, main_file=main)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.email', 'unit@example.com')
        git(self.repo, 'config', 'user.name', 'Unit Test')
        (self.repo / 'src').mkdir()
        (self.repo / 'src/a.rs').write_text('#[test]\nfn sample() {}\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'fixture')

    def test_snapshot_detects_second_change_to_preexisting_dirty_file(self):
        source = self.repo / 'src/a.rs'
        source.write_text('first change\n')
        before = state.capture_state(self.repo, extra_paths=['src/a.rs'])
        source.write_text('second change\n')
        after = state.capture_state(self.repo, extra_paths=['src/a.rs'])
        changes = state.diff_states(before, after)
        self.assertEqual(changes['src/a.rs']['change'], 'MODIFIED')

    def test_scope_allows_tracked_parent_workspace_lockfile(self):
        workspace = self.repo / 'fixtures/workspace'
        crate = workspace / 'member'
        crate.mkdir(parents=True)
        (workspace / 'Cargo.toml').write_text('[workspace]\nmembers = ["member"]\n')
        (workspace / 'Cargo.lock').write_text('version = 4\n')
        (crate / 'Cargo.toml').write_text('[package]\nname = "member"\nversion = "0.1.0"\n')
        (crate / 'lib.rs').write_text('pub fn example() {}\n')
        git(self.repo, 'add', 'fixtures/workspace')
        git(self.repo, 'commit', '-qm', 'workspace fixture')
        path = 'fixtures/workspace/Cargo.lock'
        changes = {path: {'change': 'MODIFIED'}}
        result = {'read_paths': [path],
                  'changed_paths': [{'path': path, 'reason': '更新 workspace 锁文件'}]}
        state.validate_scope('fixtures/workspace/member/lib.rs', changes, result,
                             self.repo, crate)
        (workspace / 'Cargo.toml').write_text('[package]\nname = "not-workspace"\n')
        with self.assertRaisesRegex(ValueError, '不属于当前 crate'):
            state.validate_scope('fixtures/workspace/member/lib.rs', changes, result,
                                 self.repo, crate)

    def test_reported_move_can_include_small_content_edits(self):
        source = self.repo / 'src/a.rs'
        source.write_text('pub fn validate_value() -> bool {\n    true\n}\n')
        git(self.repo, 'add', 'src/a.rs')
        git(self.repo, 'commit', '-qm', 'update source fixture')
        before = state.capture_state(self.repo)
        source.unlink()
        target = self.repo / 'src/b.rs'
        target.write_text('pub fn validate_value() -> bool {\n    false\n}\n')
        after = state.capture_state(self.repo, ['src/a.rs', 'src/b.rs'])
        changes = state.diff_states(before, after)
        self.assertEqual(changes['src/a.rs']['change'], 'DELETED')
        self.assertEqual(changes['src/b.rs']['change'], 'ADDED')
        result = {'changed_paths': [
            {'path': 'src/a.rs', 'change': 'MOVED_FROM'},
            {'path': 'src/b.rs', 'change': 'MOVED_TO'}]}
        state.apply_reported_move_hints(changes, result, self.repo, before['head'])
        self.assertEqual(changes['src/a.rs']['change'], 'MOVED_FROM')
        self.assertEqual(changes['src/b.rs']['change'], 'MOVED_TO')

    def test_reported_move_into_existing_file_uses_actual_change_types(self):
        source = self.repo / 'src/a.rs'
        source.write_text('pub fn first() {}\npub fn second() {}\n')
        target = self.repo / 'src/b.rs'
        target.write_text('// Existing destination\n')
        git(self.repo, 'add', 'src/a.rs', 'src/b.rs')
        git(self.repo, 'commit', '-qm', 'move fixture')
        before = state.capture_state(self.repo)
        source.unlink()
        target.write_text('// Existing destination\npub fn first() {}\npub fn second() {}\n')
        changes = state.diff_states(before, state.capture_state(self.repo))
        result = {'changed_paths': [
            {'path': 'src/a.rs', 'change': 'MOVED_FROM', 'reason': '合并到已有文件'},
            {'path': 'src/b.rs', 'change': 'MOVED_TO', 'reason': '接收旧内容'}]}
        state.apply_reported_move_hints(changes, result, self.repo, before['head'])
        state.reconcile_reported_changes(changes, result)
        self.assertEqual(changes['src/a.rs']['change'], 'DELETED')
        self.assertEqual(changes['src/b.rs']['change'], 'MODIFIED')
        self.assertEqual([item['change'] for item in result['changed_paths']],
                         ['DELETED', 'MODIFIED'])

    def test_reported_move_into_unrelated_existing_file_uses_actual_types(self):
        source = self.repo / 'src/a.rs'
        source.write_text('pub fn first() {}\npub fn second() {}\n')
        target = self.repo / 'src/b.rs'
        target.write_text('// Existing destination\n')
        git(self.repo, 'add', 'src/a.rs', 'src/b.rs')
        git(self.repo, 'commit', '-qm', 'move fixture')
        before = state.capture_state(self.repo)
        source.unlink()
        target.write_text('// Unrelated rewrite\n')
        changes = state.diff_states(before, state.capture_state(self.repo))
        result = {'changed_paths': [
            {'path': 'src/a.rs', 'change': 'MOVED_FROM', 'reason': '删除旧文件'},
            {'path': 'src/b.rs', 'change': 'MOVED_TO', 'reason': '修改已有文件'}]}
        state.apply_reported_move_hints(changes, result, self.repo, before['head'])
        state.reconcile_reported_changes(changes, result)
        self.assertEqual([item['change'] for item in result['changed_paths']],
                         ['DELETED', 'MODIFIED'])

    def test_reconcile_uses_snapshot_types_for_split_merge_and_wrong_labels(self):
        changes = {'src/old.rs': {'change': 'DELETED'},
                   'src/first.rs': {'change': 'ADDED'},
                   'src/second.rs': {'change': 'ADDED'},
                   'src/existing.rs': {'change': 'MODIFIED'}}
        result = {'changed_paths': [
            {'path': 'src/old.rs', 'change': 'MOVED_FROM', 'reason': '拆分旧文件'},
            {'path': 'src/first.rs', 'change': 'MOVED_TO', 'reason': '接收第一部分'},
            {'path': 'src/second.rs', 'change': 'MOVED_TO', 'reason': '接收第二部分'},
            {'path': 'src/existing.rs', 'change': 'ADDED', 'reason': '合并已有代码'}]}
        state.reconcile_reported_changes(changes, result)
        self.assertEqual({item['path']: item['change'] for item in result['changed_paths']},
                         {path: change['change'] for path, change in changes.items()})

    def test_reconcile_rejects_missing_extra_duplicate_and_invalid_paths(self):
        changes = {'src/a.rs': {'change': 'MODIFIED'}}
        for items in (
                [],
                [{'path': 'src/b.rs', 'change': 'MODIFIED'}],
                [{'path': 'src/a.rs', 'change': 'MODIFIED'},
                 {'path': 'src/a.rs', 'change': 'MODIFIED'}],
                [{'path': 'src/a.rs', 'change': 'UNKNOWN'}]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                state.reconcile_reported_changes(changes, {'changed_paths': items})

    def test_snapshot_reports_added_and_deleted_paths(self):
        before = state.capture_state(self.repo)
        (self.repo / 'src/new.rs').write_text('pub fn new() {}\n')
        (self.repo / 'src/a.rs').unlink()
        changes = state.diff_states(before, state.capture_state(self.repo))
        self.assertEqual(changes['src/new.rs']['change'], 'ADDED')
        self.assertEqual(changes['src/a.rs']['change'], 'DELETED')

    def test_snapshot_detects_ignored_rust_sources(self):
        (self.repo / '.gitignore').write_text('src/hidden.rs\n')
        before = state.capture_state(self.repo)
        (self.repo / 'src/hidden.rs').write_text('pub fn hidden() {}\n')
        after = state.capture_state(self.repo)
        self.assertEqual(state.diff_states(before, after)['src/hidden.rs']['change'], 'ADDED')

    def test_snapshot_rejects_staged_change_and_head_change(self):
        before = state.capture_state(self.repo)
        source = self.repo / 'src/a.rs'
        source.write_text('staged\n')
        git(self.repo, 'add', 'src/a.rs')
        with self.assertRaisesRegex(ValueError, '暂存区'):
            state.diff_states(before, state.capture_state(self.repo))

    def test_snapshot_rejects_head_change(self):
        before = state.capture_state(self.repo)
        git(self.repo, 'commit', '--allow-empty', '-qm', 'advance')
        with self.assertRaisesRegex(ValueError, 'HEAD'):
            state.diff_states(before, state.capture_state(self.repo))

    def test_review_result_rejects_unresolved_findings(self):
        ids = state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': 'PASS', 'evidence': '已检查'} for rule_id in ids],
            'inline_tests': [{'path': 'src/a.rs', 'function': 'sample', 'line': 2,
                              'conclusion': 'KEEP_INLINE', 'access_boundary_evidence': '覆盖私有行为'}],
            'read_paths': ['src/a.rs'], 'changed_paths': [],
            'unresolved': [{'id': 'TEST-001', 'path': 'src/a.rs', 'evidence': '未解决'}],
            'validations': []}
        with self.assertRaisesRegex(ValueError, '未解决'):
            state.validate_review_result(result, 'src/a.rs', set(), {'src/a.rs:sample:2'}, ids)

    def test_review_result_accepts_complete_clean_review_and_detects_missing_change(self):
        ids = state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(ids)],
            'inline_tests': [{'path': 'src/a.rs', 'function': 'sample', 'line': 2,
                              'conclusion': 'KEEP_INLINE', 'access_boundary_evidence': '覆盖私有行为'}],
            'read_paths': ['src/a.rs'], 'changed_paths': [], 'unresolved': [], 'validations': []}
        state.validate_review_result(result, 'src/a.rs', {}, {'src/a.rs:sample:2'}, ids)
        changes = {'src/a.rs': {'change': 'MODIFIED'}}
        with self.assertRaisesRegex(ValueError, '改动范围不符'):
            state.validate_review_result(result, 'src/a.rs', changes, {'src/a.rs:sample:2'}, ids)

    def test_review_result_rejects_failed_validation_record(self):
        ids = state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(ids)],
            'inline_tests': [{'path': 'src/a.rs', 'function': 'sample', 'line': 2,
                              'conclusion': 'KEEP_INLINE', 'access_boundary_evidence': '覆盖私有行为'}],
            'read_paths': ['src/a.rs'], 'changed_paths': [], 'unresolved': [],
            'validations': [{'command': 'cargo check', 'exit_code': 1, 'evidence': '失败'}]}
        with self.assertRaisesRegex(ValueError, '验证失败'):
            state.validate_review_result(result, 'src/a.rs', {}, {'src/a.rs:sample:2'}, ids)

    def test_failed_compound_validation_reports_the_whole_command(self):
        ids = state.rule_ids()
        command = 'git diff -- src/a.rs && test -f missing-script.sh'
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(ids)],
            'inline_tests': [], 'read_paths': ['src/a.rs'], 'changed_paths': [],
            'unresolved': [],
            'validations': [{'command': command, 'exit_code': 1,
                             'evidence': '脚本不存在'}]}
        with self.assertRaisesRegex(ValueError, 'git diff -- src/a.rs && test -f missing-script.sh'):
            state.validate_review_result(result, 'src/a.rs', {}, set(), ids)

    def test_review_result_accepts_failed_validation_retried_successfully(self):
        ids = state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(ids)],
            'inline_tests': [{'path': 'src/a.rs', 'function': 'sample', 'line': 2,
                              'conclusion': 'KEEP_INLINE', 'access_boundary_evidence': '覆盖私有行为'}],
            'read_paths': ['src/a.rs'], 'changed_paths': [], 'unresolved': [],
            'validations': [
                {'command': 'rustfmt --edition 2024 --check src/a.rs（首次检查；随后格式化）',
                 'exit_code': 1, 'evidence': '格式调整前检查失败'},
                {'command': 'rustfmt src/a.rs', 'exit_code': 0, 'evidence': '执行格式化'},
                {'command': 'rustfmt +nightly --edition 2024 --check src/a.rs',
                 'exit_code': 0, 'evidence': '格式调整后检查通过'},
                {'command': "rg -n '#[test]' src/a.rs", 'exit_code': 1,
                 'evidence': '未发现测试属性'},
                {'command': 'cargo check --all-targets --manifest-path Cargo.toml',
                 'exit_code': 101, 'evidence': '在线依赖索引暂时不可用'},
                {'command': 'cargo check --offline --all-targets --manifest-path Cargo.toml',
                 'exit_code': 0, 'evidence': '使用本地缓存完成相同目标检查'}]}
        state.validate_review_result(result, 'src/a.rs', {}, {'src/a.rs:sample:2'}, ids)

    def test_locked_cargo_success_recovers_unlocked_offline_failure(self):
        ids = state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': 'N/A', 'evidence': '已检查'}
                      for rule_id in sorted(ids)],
            'inline_tests': [], 'read_paths': ['src/a.rs'], 'changed_paths': [],
            'unresolved': [],
            'validations': [
                {'command': 'cargo check --all-targets --manifest-path Cargo.toml --offline',
                 'exit_code': 101, 'evidence': '首次编译失败'},
                {'command': 'cargo check --locked --all-targets --manifest-path Cargo.toml',
                 'exit_code': 0, 'evidence': '修复后锁定检查通过'}]}
        state.validate_review_result(result, 'src/a.rs', {}, set(), ids)
        result['validations'][0]['command'] = (
            'cargo check --all-targets --manifest-path Other.toml --offline')
        with self.assertRaisesRegex(ValueError, '单文件验证失败'):
            state.validate_review_result(result, 'src/a.rs', {}, set(), ids)

    def test_compound_success_recovers_earlier_cargo_failure(self):
        self.assertEqual(state.cargo_check_signatures(
            'git diff --check; cargo check --locked --all-targets --manifest-path Cargo.toml'),
            {('cargo', 'check', '--locked', '--all-targets', '--manifest-path', 'Cargo.toml')})
        self.assertFalse(__import__('rust_style_review').result_has_unrecovered_cargo_failure({
            'validations': [
                {'command': 'git diff --check; cargo check --locked --all-targets '
                            '--manifest-path Cargo.toml', 'exit_code': 0},
                {'command': 'cargo check --locked --all-targets '
                            '--manifest-path Cargo.toml', 'exit_code': 101}]}))

    def test_review_result_accepts_compound_rustfmt_recheck_after_failure(self):
        ids = state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(ids)],
            'inline_tests': [], 'read_paths': ['src/a.rs'],
            'changed_paths': [{'path': 'src/a.rs', 'change': 'MODIFIED', 'reason': '修复格式'}],
            'unresolved': [],
            'validations': [
                {'command': "rustfmt +nightly --config-path .infra/style/rustfmt.toml --check --edition 2024 --config skip_children=true 'src/a.rs'（修改后首次检查）",
                 'exit_code': 1, 'evidence': '首次检查发现格式差异'},
                {'command': "rustfmt +nightly --config-path .infra/style/rustfmt.toml --edition 2024 --config skip_children=true 'src/a.rs' && rustfmt +nightly --config-path .infra/style/rustfmt.toml --check --edition 2024 --config skip_children=true 'src/a.rs'",
                 'exit_code': 0, 'evidence': '格式化并复查通过'}]}
        state.validate_review_result(result, 'src/a.rs', {'src/a.rs': {'change': 'MODIFIED'}}, set(), ids)

    def test_review_result_accepts_recheck_after_moving_failed_format_path(self):
        ids = state.rule_ids()
        result = {
            'main_file': 'src/a.rs',
            'rules': [{'id': rule_id, 'status': ('N/A' if rule_id == 'VERIFY-001' else 'PASS'),
                       'evidence': '已检查'} for rule_id in sorted(ids)],
            'inline_tests': [], 'read_paths': ['src/a.rs'],
            'changed_paths': [
                {'path': 'tests/entry.rs', 'change': 'MODIFIED', 'reason': '修正模块入口'},
                {'path': 'tests/decimal/mod.rs', 'change': 'ADDED', 'reason': '移动测试主体'}],
            'unresolved': [],
            'validations': [
                {'command': "rustfmt --check 'tests/entry.rs' 'tests/entry/decimal/mod.rs'",
                 'exit_code': 1, 'evidence': '首次检查发现格式差异'},
                {'command': "rustfmt 'tests/entry.rs' 'tests/decimal/mod.rs' && rustfmt --check 'tests/entry.rs' 'tests/decimal/mod.rs'",
                 'exit_code': 0, 'evidence': '移动后格式化并复查通过'}]}
        changes = {'tests/entry.rs': {'change': 'MODIFIED'},
                   'tests/decimal/mod.rs': {'change': 'ADDED'}}
        state.validate_review_result(result, 'src/a.rs', changes, set(), ids)
        result['validations'][1]['command'] = "rustfmt --check 'tests/entry.rs'"
        with self.assertRaisesRegex(ValueError, '单文件验证失败'):
            state.validate_review_result(result, 'src/a.rs', changes, set(), ids)

    def test_scope_accepts_agent_reported_cross_file_addition(self):
        (self.repo / 'src/lib.rs').write_text('mod helper;\n')
        (self.repo / 'src/helper.rs').write_text('pub fn helper() {}\n')
        result = {'read_paths': ['src/lib.rs', 'src/helper.rs'],
                  'changed_paths': [{'path': 'src/helper.rs', 'change': 'ADDED', 'reason': '补齐主模块'}]}
        changes = {'src/helper.rs': {'change': 'ADDED'}}
        state.validate_scope('src/lib.rs', changes, result, self.repo, self.repo)
        (self.repo / 'src/other.rs').write_text('pub fn other() {}\n')
        result['read_paths'].append('src/other.rs')
        result['changed_paths'][0]['path'] = 'src/other.rs'
        changes = {'src/other.rs': {'change': 'ADDED'}}
        state.validate_scope('src/lib.rs', changes, result, self.repo, self.repo)

    def test_scope_allows_file_declaring_trait_used_by_main_file(self):
        (self.repo / 'src/a.rs').write_text('struct Adapter;\nimpl Contract for Adapter {}\n')
        (self.repo / 'src/contract.rs').write_text('pub trait Contract {}\n')
        result = {'read_paths': ['src/a.rs', 'src/contract.rs'],
                  'changed_paths': [{'path': 'src/contract.rs', 'change': 'MODIFIED',
                                     'reason': '在 trait 声明处添加适用属性'}]}
        changes = {'src/contract.rs': {'change': 'MODIFIED'}}
        state.validate_scope('src/a.rs', changes, result, self.repo, self.repo)

    def test_scope_allows_related_test_file_referencing_main_declaration(self):
        (self.repo / 'src/a.rs').write_text('pub struct ValidationArgument;\n')
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/a_tests.rs').write_text(
            'use fixture::ValidationArgument;\nfn helper(_: ValidationArgument) {}\n')
        result = {'read_paths': ['src/a.rs', 'tests/a_tests.rs'],
                  'changed_paths': [{'path': 'tests/a_tests.rs', 'change': 'MODIFIED',
                                     'reason': '调整此类型相关测试的命名'}]}
        changes = {'tests/a_tests.rs': {'change': 'MODIFIED'}}
        state.validate_scope('src/a.rs', changes, result, self.repo, self.repo)

    def test_scope_accepts_related_added_test_file_without_read_path(self):
        (self.repo / 'src/a.rs').write_text('pub struct ValidationArgument;\n')
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/a_tests.rs').write_text(
            'use fixture::ValidationArgument;\n#[test]\nfn accepts_argument() {}\n')
        result = {'read_paths': ['src/a.rs'],
                  'changed_paths': [{'path': 'tests/a_tests.rs', 'change': 'ADDED',
                                     'reason': '迁移该类型的公开行为测试'}]}
        state.validate_scope('src/a.rs', {'tests/a_tests.rs': {'change': 'ADDED'}},
                             result, self.repo, self.repo)

    def test_scope_accepts_macro_source_used_by_main_file(self):
        (self.repo / 'src/atomic/macros').mkdir(parents=True)
        (self.repo / 'src/atomic/atomic_usize.rs').write_text(
            'impl_atomic_number!(AtomicUsize);\n')
        (self.repo / 'src/atomic/macros/impl_atomic_number.rs').write_text(
            'macro_rules! impl_atomic_number { ($name:ident) => {} }\n')
        result = {'read_paths': ['src/atomic/atomic_usize.rs',
                                 'src/atomic/macros/impl_atomic_number.rs'],
                  'changed_paths': [{'path': 'src/atomic/macros/impl_atomic_number.rs',
                                     'change': 'MODIFIED', 'reason': '为生成的构造函数添加属性'}]}
        state.validate_scope('src/atomic/atomic_usize.rs',
                             {'src/atomic/macros/impl_atomic_number.rs': {'change': 'MODIFIED'}},
                             result, self.repo, self.repo)

    def test_scope_allows_cargo_test_entry_reaching_nested_test_file(self):
        (self.repo / 'tests/protocol').mkdir(parents=True)
        (self.repo / 'tests/protocol_tests.rs').write_text('mod protocol;\n')
        (self.repo / 'tests/protocol/mod.rs').write_text('mod sample_tests;\n')
        (self.repo / 'tests/protocol/sample_tests.rs').write_text('#[test]\nfn sample() {}\n')
        result = {'read_paths': ['tests/protocol/sample_tests.rs', 'tests/protocol_tests.rs'],
                  'changed_paths': [{'path': 'tests/protocol_tests.rs', 'change': 'ADDED',
                                     'reason': '新增 Cargo 集成测试入口以接入 protocol 测试'}]}
        changes = {'tests/protocol_tests.rs': {'change': 'ADDED'}}
        state.validate_scope('tests/protocol/sample_tests.rs', changes, result, self.repo, self.repo)

    def test_scope_allows_unread_added_test_entry_when_module_tree_proves_relation(self):
        (self.repo / 'tests/security').mkdir(parents=True)
        (self.repo / 'tests/security.rs').write_text('mod security;\n')
        (self.repo / 'tests/security/mod.rs').write_text('mod redaction_tests;\n')
        (self.repo / 'tests/security/redaction_tests.rs').write_text('#[test]\nfn sample() {}\n')
        result = {'read_paths': ['tests/security/redaction_tests.rs', 'tests/security/mod.rs'],
                  'changed_paths': [{'path': 'tests/security.rs', 'change': 'ADDED',
                                     'reason': '新增 Cargo 测试入口以暴露 security 测试模块'}]}
        changes = {'tests/security.rs': {'change': 'ADDED'}}
        state.validate_scope('tests/security/redaction_tests.rs', changes, result, self.repo, self.repo)

    def test_scope_allows_nested_test_migration_from_production_module(self):
        (self.repo / 'src/text').mkdir(parents=True)
        (self.repo / 'src/text/allowed_chars.rs').write_text('pub struct AllowedChars;\n')
        (self.repo / 'tests/text').mkdir(parents=True)
        (self.repo / 'tests/text_tests.rs').write_text('mod text;\n')
        (self.repo / 'tests/text/mod.rs').write_text('mod allowed_chars_tests;\n')
        (self.repo / 'tests/text/allowed_chars_tests.rs').write_text(
            'use fixture::AllowedChars;\n#[test]\nfn allowed_chars() { let _ = AllowedChars; }\n')
        paths = [
            'src/text/allowed_chars.rs',
            'tests/text_tests.rs',
            'tests/text/mod.rs',
            'tests/text/allowed_chars_tests.rs',
        ]
        result = {
            'read_paths': [path for path in paths if path != 'tests/text/allowed_chars_tests.rs'],
            'changed_paths': [
                {'path': path, 'reason': '将公开行为测试迁入对应的嵌套集成测试模块'}
                for path in paths],
        }
        changes = {
            'src/text/allowed_chars.rs': {'change': 'MODIFIED'},
            'tests/text_tests.rs': {'change': 'ADDED'},
            'tests/text/mod.rs': {'change': 'ADDED'},
            'tests/text/allowed_chars_tests.rs': {'change': 'ADDED'},
        }
        state.validate_scope('src/text/allowed_chars.rs', changes, result, self.repo, self.repo)

    def test_scope_uses_move_destination_to_validate_related_module_change(self):
        (self.repo / 'tests/registry').mkdir(parents=True)
        (self.repo / 'tests/registry/inventory_error_tests.rs').write_text('#[test]\nfn sample() {}\n')
        (self.repo / 'tests/registry/mod.rs').write_text('mod inventory_error_tests;\n')
        result = {
            'read_paths': ['tests/inventory_error_tests.rs', 'tests/registry/mod.rs'],
            'changed_paths': [
                {'path': 'tests/inventory_error_tests.rs', 'change': 'MOVED_FROM',
                 'reason': '移动到 registry 测试模块'},
                {'path': 'tests/registry/inventory_error_tests.rs', 'change': 'MOVED_TO',
                 'reason': '接收原测试文件'},
                {'path': 'tests/registry/mod.rs', 'change': 'MODIFIED',
                 'reason': '声明移动后的测试模块'},
            ]}
        changes = {
            'tests/inventory_error_tests.rs': {'change': 'MOVED_FROM'},
            'tests/registry/inventory_error_tests.rs': {'change': 'MOVED_TO'},
            'tests/registry/mod.rs': {'change': 'MODIFIED'},
        }
        state.validate_scope('tests/inventory_error_tests.rs', changes, result, self.repo, self.repo)

    def test_scope_accepts_agent_reported_addition_in_another_directory(self):
        (self.repo / 'src/other').mkdir()
        (self.repo / 'src/other/mod.rs').write_text('mod renamed;\n')
        (self.repo / 'src/renamed.rs').write_text('pub fn unrelated() {}\n')
        result = {'read_paths': ['src/other/mod.rs', 'src/renamed.rs'],
                  'changed_paths': [{'path': 'src/renamed.rs', 'change': 'ADDED', 'reason': '迁移模块'}]}
        state.validate_scope('src/other/mod.rs',
                             {'src/renamed.rs': {'change': 'ADDED'}},
                             result, self.repo, self.repo)

    def test_scope_accepts_agent_reported_manifest_change(self):
        (self.repo / 'Cargo.toml').write_text(
            '[package]\nname = "fixture"\nversion = "0.1.0"\nedition = "2024"\n')
        (self.repo / 'tests/binding').mkdir(parents=True)
        (self.repo / 'tests/mod.rs').write_text('mod binding;\n')
        (self.repo / 'tests/binding/mod.rs').write_text('mod sample_tests;\n')
        (self.repo / 'tests/binding/sample_tests.rs').write_text('#[test]\nfn sample() {}\n')
        git(self.repo, 'add', 'Cargo.toml', 'tests')
        git(self.repo, 'commit', '-qm', 'add integration test fixture')
        with (self.repo / 'Cargo.toml').open('a') as manifest:
            manifest.write('\n[[test]]\nname = "integration_tests"\npath = "tests/mod.rs"\n')
        result = {
            'read_paths': ['tests/binding/sample_tests.rs', 'Cargo.toml', 'tests/mod.rs'],
            'changed_paths': [{'path': 'Cargo.toml', 'change': 'MODIFIED',
                               'reason': '注册 Cargo 集成测试入口'}],
            'validations': [{'command': 'cargo metadata --no-deps --format-version 1',
                             'exit_code': 0, 'evidence': '目标已出现在 metadata'}]}
        changes = {'Cargo.toml': {'change': 'MODIFIED'}}
        state.validate_scope('tests/binding/sample_tests.rs', changes, result, self.repo, self.repo)
        with (self.repo / 'Cargo.toml').open('a') as manifest:
            manifest.write('autotests = false\n')
        state.validate_scope('tests/binding/sample_tests.rs', changes, result, self.repo, self.repo)

    def test_scope_allows_nested_test_file_when_aggregate_entry_moves(self):
        (self.repo / 'tests/binding').mkdir(parents=True)
        (self.repo / 'tests/mod.rs').write_text('mod binding;\n')
        (self.repo / 'tests/binding/mod.rs').write_text('mod sample_tests;\n')
        (self.repo / 'tests/binding/sample_tests.rs').write_text('#[test]\nfn sample() {}\n')
        git(self.repo, 'add', 'tests')
        git(self.repo, 'commit', '-qm', 'add nested integration test fixture')
        (self.repo / 'tests/mod.rs').rename(self.repo / 'tests.rs')
        changes = {
            'tests/mod.rs': {'change': 'MOVED_FROM'},
            'tests.rs': {'change': 'MOVED_TO'}}
        result = {
            'read_paths': ['tests/binding/sample_tests.rs', 'tests/mod.rs', 'tests.rs'],
            'changed_paths': [
                {'path': path, 'reason': '将测试聚合入口移至 Cargo 自动发现路径'}
                for path in changes]}
        state.validate_scope('tests/binding/sample_tests.rs', changes, result, self.repo, self.repo)

    def test_main_file_can_be_deleted_without_a_move_target(self):
        result = {'read_paths': ['src/a.rs'],
                  'changed_paths': [{'path': 'src/a.rs', 'change': 'DELETED', 'reason': '删除'}]}
        state.validate_scope('src/a.rs', {'src/a.rs': {'change': 'DELETED'}},
                             result, self.repo, self.repo)

    def test_agent_can_delete_another_read_file(self):
        result = {'read_paths': ['src/a.rs', 'src/obsolete.rs'],
                  'changed_paths': [{'path': 'src/obsolete.rs', 'change': 'DELETED',
                                     'reason': '删除不再使用的旧模块'}]}
        state.validate_scope('src/a.rs', {'src/obsolete.rs': {'change': 'DELETED'}},
                             result, self.repo, self.repo)

    def test_main_file_can_be_split_into_registered_type_modules(self):
        (self.repo / 'src/a.rs').write_text('pub struct First;\npub struct Second;\n')
        (self.repo / 'src/mod.rs').write_text('mod a;\n')
        git(self.repo, 'add', 'src')
        git(self.repo, 'commit', '-qm', 'add combined module')
        before = state.capture_state(self.repo)
        (self.repo / 'src/a.rs').unlink()
        (self.repo / 'src/first.rs').write_text('pub struct First;\n')
        (self.repo / 'src/second.rs').write_text('pub struct Second;\n')
        (self.repo / 'src/mod.rs').write_text('mod first;\nmod second;\n')
        changes = state.diff_states(before, state.capture_state(self.repo))
        result = {
            'read_paths': ['src/a.rs', 'src/mod.rs'],
            'changed_paths': [
                {'path': path, 'change': change['change'], 'reason': '按类型拆分模块'}
                for path, change in changes.items()],
        }
        state.validate_scope('src/a.rs', changes, result, self.repo, self.repo)

    def test_scope_accepts_paired_main_file_move_without_reading_new_destination(self):
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/mod.rs').write_text('mod binding;\n')
        git(self.repo, 'add', 'tests/mod.rs')
        git(self.repo, 'commit', '-qm', 'add aggregate test module')
        (self.repo / 'tests/mod.rs').rename(self.repo / 'tests/main.rs')
        changes = {
            'tests/mod.rs': {'change': 'MOVED_FROM'},
            'tests/main.rs': {'change': 'MOVED_TO'}}
        result = {
            'read_paths': ['tests/mod.rs'],
            'changed_paths': [
                {'path': path, 'change': changes[path]['change'], 'reason': '迁移测试聚合入口'}
                for path in changes]}
        state.validate_scope('tests/mod.rs', changes, result, self.repo, self.repo)

    def test_inline_test_candidates_ignore_comments_and_string_literals(self):
        source = self.repo / 'src/a.rs'
        source.write_text('''// #[test] fn in_comment() {}
const SAMPLE: &str = r"#[test] fn in_string() {}";
#[test]
async fn actual_test() {}
''')
        self.assertEqual(state.inline_test_ids(self.repo, 'src/a.rs'),
                         {'src/a.rs:actual_test:4'})


if __name__ == '__main__':
    unittest.main()

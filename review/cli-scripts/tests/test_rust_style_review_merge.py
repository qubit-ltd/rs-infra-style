import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'rust_style_review_merge.py'
spec = importlib.util.spec_from_file_location('rust_style_review_merge', SCRIPT)
merge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(merge)


def git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode())
    return result.stdout


class MergeUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.email', 'unit@example.com')
        git(self.repo, 'config', 'user.name', 'Unit Test')
        (self.repo / 'src').mkdir()
        (self.repo / 'src/a.rs').write_text('a\nb\nc\nd\ne\nf\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'fixture')
        self.head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()

    def clone(self, name):
        target = self.repo.parent / name
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(target)], check=True)
        git(target, 'config', 'user.email', 'unit@example.com')
        git(target, 'config', 'user.name', 'Unit Test')
        return target

    def test_identical_worker_change_is_already_merged(self):
        integration = self.clone('integration')
        first = self.clone('first')
        second = self.clone('second')
        for tree in (first, second):
            (tree / 'src/a.rs').write_text('pub fn same() {}\n')
        results = merge.integrate_workers(integration, [first, second], self.head,
                                          self.repo.parent / 'runtime',
                                          [{'src/a.rs'}, {'src/a.rs'}])
        self.assertFalse(any(result['unresolved'] for result in results), results)
        self.assertIn('src/a.rs', results[1]['identical_paths'])

    def test_disjoint_text_changes_merge_cleanly(self):
        integration = self.clone('integration')
        first, second = self.clone('first'), self.clone('second')
        (first / 'src/a.rs').write_text('A\nb\nc\nd\ne\nf\n')
        (second / 'src/a.rs').write_text('a\nb\nc\nd\ne\nF\n')
        results = merge.integrate_workers(integration, [first, second], self.head,
                                          self.repo.parent / 'runtime',
                                          [{'src/a.rs'}, {'src/a.rs'}])
        self.assertFalse(any(result['unresolved'] for result in results), results)
        self.assertIn('src/a.rs', results[1]['auto_merged_paths'])
        self.assertEqual((integration / 'src/a.rs').read_text(), 'A\nb\nc\nd\ne\nF\n')

    def test_shared_path_is_deferred_while_unique_paths_merge(self):
        integration = self.clone('integration')
        first, second = self.clone('first'), self.clone('second')
        (first / 'src/a.rs').write_text('first\n')
        (first / 'src/first.rs').write_text('pub fn first() {}\n')
        (second / 'src/a.rs').write_text('second\n')
        (second / 'src/second.rs').write_text('pub fn second() {}\n')
        results = merge.integrate_workers(integration, [first, second], self.head,
                                          self.repo.parent / 'runtime',
                                          [{'src/a.rs', 'src/first.rs'},
                                           {'src/a.rs', 'src/second.rs'}],
                                          deferred_paths={'src/a.rs'})
        self.assertFalse(any(result['unresolved'] for result in results), results)
        self.assertEqual([result['deferred_paths'] for result in results],
                         [['src/a.rs'], ['src/a.rs']])
        self.assertEqual((integration / 'src/a.rs').read_text(), 'a\nb\nc\nd\ne\nf\n')
        self.assertTrue((integration / 'src/first.rs').is_file())
        self.assertTrue((integration / 'src/second.rs').is_file())

    def test_conflict_does_not_partially_apply_worker(self):
        integration = self.clone('integration')
        first, worker = self.clone('first'), self.clone('worker')
        (first / 'src/a.rs').write_text('pub fn ours() {}\n')
        (first / 'src/first.rs').write_text('pub fn first() {}\n')
        (worker / 'src/a.rs').write_text('pub fn theirs() {}\n')
        (worker / 'src/new.rs').write_text('pub fn new() {}\n')
        results = merge.integrate_workers(integration, [first, worker], self.head,
                                          self.repo.parent / 'runtime',
                                          [{'src/a.rs', 'src/first.rs'}, {'src/a.rs', 'src/new.rs'}])
        self.assertTrue(results[1]['unresolved'])
        self.assertEqual((integration / 'src/a.rs').read_text(), 'pub fn ours() {}\n')
        self.assertFalse((integration / 'src/new.rs').exists())
        self.assertTrue((integration / 'src/first.rs').is_file())

    def test_delete_modify_conflict_is_retained(self):
        integration = self.clone('integration')
        first, second = self.clone('first'), self.clone('second')
        (first / 'src/a.rs').write_text('ours\n')
        (second / 'src/a.rs').unlink()
        results = merge.integrate_workers(integration, [first, second], self.head,
                                          self.repo.parent / 'runtime',
                                          [{'src/a.rs'}, {'src/a.rs'}])
        self.assertTrue(results[1]['unresolved'])
        self.assertEqual((integration / 'src/a.rs').read_text(), 'ours\n')

    def test_different_same_path_additions_conflict(self):
        integration = self.clone('integration')
        first, second = self.clone('first'), self.clone('second')
        (first / 'src/new.rs').write_text('first\n')
        (second / 'src/new.rs').write_text('second\n')
        results = merge.integrate_workers(integration, [first, second], self.head,
                                          self.repo.parent / 'runtime',
                                          [{'src/new.rs'}, {'src/new.rs'}])
        self.assertTrue(results[1]['unresolved'])
        self.assertEqual((integration / 'src/new.rs').read_text(), 'first\n')

    def test_binary_conflict_is_not_auto_merged(self):
        integration = self.clone('integration')
        first, second = self.clone('first'), self.clone('second')
        (first / 'src/a.rs').write_bytes(b'ours\x00data\n')
        (second / 'src/a.rs').write_bytes(b'theirs\x00data\n')
        results = merge.integrate_workers(integration, [first, second], self.head,
                                          self.repo.parent / 'runtime',
                                          [{'src/a.rs'}, {'src/a.rs'}])
        self.assertTrue(results[1]['unresolved'])
        self.assertEqual((integration / 'src/a.rs').read_bytes(), b'ours\x00data\n')

    def test_status_returns_changed_paths_without_reading_contents(self):
        (self.repo / 'src/a.rs').write_text('pub fn changed() {}\n')
        (self.repo / 'src/new.rs').write_text('pub fn new() {}\n')
        self.assertEqual(merge.changed_paths(self.repo, 'HEAD'), ['src/a.rs', 'src/new.rs'])

    def test_multiple_text_conflict_blocks_are_not_command_failures(self):
        runtime = self.repo.parent
        base = b'first\n' + b'context\n' * 12 + b'last\n'
        ours = base.replace(b'first', b'ours-first').replace(b'last', b'ours-last')
        theirs = base.replace(b'first', b'theirs-first').replace(b'last', b'theirs-last')
        with self.assertRaisesRegex(ValueError, '三方文本合并冲突.*src/a.rs') as raised:
            merge._merge_text(runtime, 'src/a.rs', ours, base, theirs)
        self.assertEqual(raised.exception.merged.count(b'<<<<<<< integration'), 2)

    def test_path_validation_rejects_parent_escape(self):
        with self.assertRaises(ValueError):
            merge.safe_path('../outside.rs')


if __name__ == '__main__':
    unittest.main()

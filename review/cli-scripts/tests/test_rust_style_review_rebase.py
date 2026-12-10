import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_rebase as rebase
import rust_style_review as runner


def git(tree, *args):
    return subprocess.check_output(['git', '-C', str(tree), *args], stderr=subprocess.PIPE)


class CurrentHeadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        (self.repo / 'a.rs').write_text('a\nb\nc\nd\ne\nf\n')
        (self.repo / 'Cargo.toml').write_text('old dependencies\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'baseline')
        self.base = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.source = self.root / 'review'
        git(self.repo, 'worktree', 'add', '--detach', str(self.source), self.base)
        self.runtime = self.root / 'run'
        self.runtime.mkdir()

    def advance(self, text):
        (self.repo / 'a.rs').write_text(text)
        (self.repo / 'Cargo.toml').write_text('new dependencies\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'new interfaces')
        return git(self.repo, 'rev-parse', 'HEAD').decode().strip()

    def prepare(self, head, agent=None):
        return rebase.prepare_current_head(self.repo, self.source, self.base, head,
                                           self.runtime, {'a.rs'}, model=None,
                                           env=os.environ, run_codex=agent)

    def test_three_way_preserves_new_head_changes_and_dependencies(self):
        (self.source / 'a.rs').write_text('A\nb\nc\nd\ne\nf\n')
        head = self.advance('a\nb\nc\nd\ne\nF\n')
        tree, approved = self.prepare(head)
        self.assertEqual((tree / 'a.rs').read_text(), 'A\nb\nc\nd\ne\nF\n')
        self.assertEqual((tree / 'Cargo.toml').read_text(), 'new dependencies\n')
        self.assertEqual((self.repo / 'a.rs').read_text(), 'a\nb\nc\nd\ne\nF\n')
        self.assertEqual(approved, {'a.rs'})
        self.assertFalse(git(tree, 'diff', '--cached'))

    def test_conflict_resolver_receives_versions_and_changes_only_conflict_paths(self):
        (self.source / 'a.rs').write_text('reviewed\n')
        head = self.advance('current API\n')

        def agent(command, log, prompt, env):
            self.assertIn('保留当前 HEAD 的功能和公共 API', prompt)
            tree = Path(command[command.index('-C') + 1])
            (tree / 'a.rs').write_text('current API with review\n')
            output = Path(command[command.index('--output-last-message') + 1])
            output.write_text(json.dumps({'resolved_paths': [
                {'path': 'a.rs', 'evidence': '保留新接口并应用风格修正'}]}))
            return subprocess.CompletedProcess(command, 0)

        tree, approved = self.prepare(head, agent)
        self.assertEqual((tree / 'a.rs').read_text(), 'current API with review\n')
        self.assertEqual(approved, {'a.rs'})
        self.assertEqual((self.repo / 'a.rs').read_text(), 'current API\n')

    def test_conflict_resolver_cannot_change_current_dependency_inputs(self):
        (self.source / 'a.rs').write_text('reviewed\n')
        head = self.advance('current API\n')

        def agent(command, log, prompt, env):
            tree = Path(command[command.index('-C') + 1])
            (tree / 'Cargo.toml').write_text('overwritten dependencies\n')
            Path(command[command.index('--output-last-message') + 1]).write_text(
                json.dumps({'resolved_paths': [{'path': 'a.rs', 'evidence': 'resolved'}]}))
            return subprocess.CompletedProcess(command, 0)

        with self.assertRaisesRegex(RuntimeError, '范围外|依赖'):
            self.prepare(head, agent)
        self.assertEqual((self.repo / 'Cargo.toml').read_text(), 'new dependencies\n')

    def test_writeback_wrapper_revalidates_the_merged_current_head(self):
        (self.source / 'a.rs').write_text('A\nb\nc\nd\ne\nf\n')
        head = self.advance('a\nb\nc\nd\ne\nF\n')
        with patch.object(runner, 'run_project_validation', return_value={'ok': True}) as validation, \
                patch.object(runner, 'write_back') as writeback:
            runner.write_back_review(self.repo, self.source, self.base, self.runtime,
                                     {'a.rs'}, {'a.rs'}, os.environ, None)
        stage = validation.call_args.args[0]
        self.assertEqual(writeback.call_args.args[2], head)
        self.assertEqual(writeback.call_args.args[1], stage)
        self.assertEqual((self.repo / 'a.rs').read_text(), 'a\nb\nc\nd\ne\nF\n')

    def test_resume_recreates_a_missing_projection_without_overwriting_old_logs(self):
        (self.source / 'a.rs').write_text('A\nb\nc\nd\ne\nf\n')
        head = self.advance('a\nb\nc\nd\ne\nF\n')
        tree, _ = self.prepare(head)
        git(self.repo, 'worktree', 'remove', '--force', str(tree))
        replacement, approved = self.prepare(head)
        self.assertNotEqual(replacement, tree)
        self.assertTrue((self.runtime / 'logs' / tree.name).is_dir())
        self.assertEqual((replacement / 'a.rs').read_text(), 'A\nb\nc\nd\ne\nF\n')
        self.assertEqual(approved, {'a.rs'})


if __name__ == '__main__':
    unittest.main()

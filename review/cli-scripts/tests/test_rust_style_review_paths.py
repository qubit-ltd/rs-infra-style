"""Regression coverage for moved review tasks and exception policy aliases."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rust_style_review_paths import exact_moves, tree_moves, resolve_task, exception_overlay
import rust_style_review_state as state


class PathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tree = Path(self.temp.name)
        self.git('init', '-q')
        (self.tree / 'old.rs').write_text('fn preserved() {}\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'baseline')
        self.before = state.capture_state(self.tree)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.tree), *args], check=True, capture_output=True)

    def test_round_baseline_resolves_new_uncommitted_task_move(self):
        baseline_temp = tempfile.TemporaryDirectory()
        self.addCleanup(baseline_temp.cleanup)
        baseline = Path(baseline_temp.name) / 'round-base'
        subprocess.run(['git', 'clone', '-q', str(self.tree), str(baseline)], check=True)
        (baseline / 'new_task.rs').write_text('fn new_task() {}\n')
        (self.tree / 'destination.rs').write_text('fn new_task() {}\n')
        self.assertEqual(resolve_task(self.tree, 'new_task.rs', base_tree=baseline), 'destination.rs')

    def move(self):
        (self.tree / 'old.rs').rename(self.tree / 'new.rs')

    def config(self):
        target = self.tree / '.infra/style/exceptions.toml'
        target.parent.mkdir(parents=True)
        target.write_text('format = 1\n# retain comment\n[[exceptions]]\nrule = "coverage-cfg"\npath = "old.rs"\nreason = "keep reason"\n')
        return target

    def companion_baseline(self):
        config = self.config()
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'policy baseline')
        self.before = state.capture_state(self.tree, ['.infra/style/exceptions.toml'])
        self.move()
        config.write_text(config.read_text().replace('old.rs', 'new.rs'))
        return config, state.diff_states(self.before, state.capture_state(self.tree, ['.infra/style/exceptions.toml']))

    def test_policy_path_only_companion_is_allowed_with_verified_move(self):
        config, changes = self.companion_baseline()
        state.validate_style_paths(changes, tree=self.tree, main_file='new.rs')
        import rust_style_review_pipeline as pipeline
        self.assertIn('.infra/style/exceptions.toml', pipeline.style_changes(self.tree))

    def test_policy_edit_without_move_or_with_changed_reason_remains_forbidden(self):
        config, changes = self.companion_baseline()
        config.write_text(config.read_text().replace('keep reason', 'different exemption'))
        changes = state.diff_states(self.before, state.capture_state(self.tree, ['.infra/style/exceptions.toml']))
        with self.assertRaises(ValueError):
            state.validate_style_paths(changes, tree=self.tree, main_file='new.rs')
        config.write_text(config.read_text().replace('different exemption', 'keep reason'))
        changes = state.diff_states(self.before, state.capture_state(self.tree, ['.infra/style/exceptions.toml']))
        with self.assertRaises(ValueError):
            state.validate_style_paths({'.infra/style/exceptions.toml': changes['.infra/style/exceptions.toml']}, tree=self.tree)

    def test_companion_rejects_other_policy_edits_and_ambiguous_moves(self):
        config, changes = self.companion_baseline()
        valid = config.read_text()
        for edit in (valid.replace('coverage-cfg', 'other-rule'),
                     valid.replace('retain comment', 'changed comment'),
                     valid + '\n[[exceptions]]\nrule="other"\npath="new.rs"\nreason="new"\n'):
            with self.subTest(edit=edit):
                config.write_text(edit)
                changes = state.diff_states(self.before, state.capture_state(self.tree, ['.infra/style/exceptions.toml']))
                with self.assertRaises(ValueError):
                    state.validate_style_paths(changes, tree=self.tree)
        config.write_text(valid)
        (self.tree / 'duplicate.rs').write_bytes((self.tree / 'new.rs').read_bytes())
        changes = state.diff_states(self.before, state.capture_state(self.tree, ['.infra/style/exceptions.toml']))
        with self.assertRaises(ValueError):
            state.validate_style_paths(changes, tree=self.tree)

    def test_companion_reaches_real_writeback_without_losing_policy(self):
        import tempfile
        from rust_style_review_pipeline import style_changes
        from rust_style_review_writeback import write_back
        config = self.config()
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'policy baseline')
        head = self.git('rev-parse', 'HEAD').stdout.decode().strip()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        runtime = Path(temporary.name)
        worker = runtime / 'worker'
        self.git('worktree', 'add', '--detach', str(worker), head)
        (worker / 'old.rs').rename(worker / 'new.rs')
        policy = worker / '.infra/style/exceptions.toml'
        policy.write_text(policy.read_text().replace('old.rs', 'new.rs'))
        def no_agent(*args, **kwargs):
            raise AssertionError('clean companion merge must not need an agent')
        result = write_back(self.tree, worker, head, runtime / 'writeback', style_changes(worker),
                            run_codex=no_agent)
        self.assertFalse(result['conflict_paths'])
        self.assertIn('.infra/style/exceptions.toml', result['applied_paths'])
        self.assertIn('path = "new.rs"', config.read_text())
        self.assertIn('reason = "keep reason"', config.read_text())
        self.assertTrue((self.tree / 'new.rs').is_file())

    def test_final_validation_keeps_approved_policy_companion_in_report(self):
        from rust_style_review_checks import finalize_style
        config, changes = self.companion_baseline()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        def no_agent(*args, **kwargs):
            raise AssertionError('read-only validation must not call an agent')
        report = finalize_style(self.tree, Path(temporary.name), ['.infra/style/exceptions.toml'],
                                run_codex=no_agent, alignment=False)
        self.assertTrue(report['ok'], report['unresolved'])
        self.assertIn('.infra/style/exceptions.toml', report['changed_paths'])

    def test_untracked_destination_is_resolved_without_writing_git(self):
        self.move()
        self.assertEqual(tree_moves(self.tree), {'old.rs': 'new.rs'})
        self.assertEqual(resolve_task(self.tree, 'old.rs'), 'new.rs')
        self.assertEqual(self.git('diff', '--cached').stdout, b'')

    def test_duplicate_targets_are_not_arbitrarily_paired(self):
        self.move()
        (self.tree / 'copy.rs').write_bytes((self.tree / 'new.rs').read_bytes())
        changes = state.diff_states(self.before, state.capture_state(self.tree))
        self.assertEqual(exact_moves(changes), {})
        self.assertEqual(changes['old.rs']['change'], 'DELETED')
        self.assertEqual(tree_moves(self.tree), {})

    def test_multiple_identical_sources_cannot_claim_one_destination(self):
        (self.tree / 'other.rs').write_bytes((self.tree / 'old.rs').read_bytes())
        self.git('add', 'other.rs')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'second source')
        self.move()
        (self.tree / 'other.rs').unlink()
        self.assertEqual(tree_moves(self.tree), {})

    def test_exception_cannot_cross_source_role(self):
        config = self.config()
        (self.tree / 'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.1.0"\n')
        (self.tree / 'tests').mkdir()
        (self.tree / 'old.rs').rename(self.tree / 'tests/new.rs')
        with self.assertRaisesRegex(ValueError, '源码角色'):
            exception_overlay(self.tree)
        self.assertIn('old.rs', config.read_text())

    def test_modified_destination_and_deletion_have_no_alias(self):
        self.move()
        (self.tree / 'new.rs').write_text('fn changed() {}\n')
        with self.assertRaisesRegex(ValueError, '候选'):
            resolve_task(self.tree, 'old.rs')
        (self.tree / 'new.rs').unlink()
        self.assertEqual(tree_moves(self.tree), {})

    def test_exception_overlay_preserves_original_and_reason(self):
        config = self.config()
        original = config.read_bytes()
        self.move()
        overlay = exception_overlay(self.tree)
        self.assertEqual(overlay['aliases'], {'old.rs': 'new.rs'})
        self.assertIn(b'path = "new.rs"', overlay['effective'])
        self.assertIn(b'# retain comment', overlay['effective'])
        self.assertIn(b'reason = "keep reason"', overlay['effective'])
        self.assertEqual(config.read_bytes(), original)

    def test_ambiguous_exception_fails_closed(self):
        self.config()
        self.move()
        (self.tree / 'copy.rs').write_bytes((self.tree / 'new.rs').read_bytes())
        with self.assertRaisesRegex(ValueError, '没有唯一纯移动目标'):
            exception_overlay(self.tree)

    def test_old_move_read_is_satisfied_only_by_actual_destination_read(self):
        self.move()
        changes = state.diff_states(self.before, state.capture_state(self.tree))
        report = {'changed_paths': [{'path': p, 'reason': 'Preserve module identity'} for p in changes],
                  'read_paths': ['new.rs']}
        state.validate_scope('other.rs', changes, report, self.tree, self.tree)
        report['read_paths'] = []
        with self.assertRaisesRegex(ValueError, '缺少读取记录'):
            state.validate_scope('other.rs', changes, report, self.tree, self.tree)

    def test_symlink_destination_cannot_supply_move_evidence(self):
        (self.tree / 'old.rs').unlink()
        (self.tree / 'new.rs').symlink_to('/etc/passwd')
        with self.assertRaises(ValueError):
            tree_moves(self.tree)

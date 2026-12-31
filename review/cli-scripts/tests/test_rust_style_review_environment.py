import importlib
from pathlib import Path
import sys
import tempfile
import json
import subprocess
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'original/app'
        self.tree = self.root / 'runtime/integration'
        self.repo.mkdir(parents=True)
        self.tree.mkdir(parents=True)

    def prepare(self):
        module = importlib.import_module('rust_style_review_environment')
        return module.prepare_dependencies(self.repo, self.tree, self.tree.parent)

    def crate(self, path, deps=''):
        path.mkdir(parents=True, exist_ok=True)
        (path / 'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.1.0"\n' + deps)
        (path / 'lib.rs').write_text('// original\n')

    def test_recursive_snapshots_preserve_dirty_inputs_without_touching_originals(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b = self.repo.parent / 'b'
        c = self.repo.parent / 'c'
        self.crate(b, '[target.\'cfg(unix)\'.dependencies]\nc={path="../c"}\n')
        self.crate(c)
        (b / 'untracked.rs').write_text('// dirty\n')
        (b / 'target').mkdir()
        (b / 'target/cache').write_text('cache')
        report = self.prepare()
        self.assertEqual(len(report), 2)
        copy = self.tree.parent / 'b'
        self.assertFalse(copy.is_symlink())
        self.assertEqual((copy / 'untracked.rs').read_text(), '// dirty\n')
        self.assertFalse((copy / 'target').exists())
        (copy / 'lib.rs').write_text('// formatted\n')
        self.prepare()
        self.assertEqual((copy / 'lib.rs').read_text(), '// formatted\n')
        self.assertEqual((b / 'lib.rs').read_text(), '// original\n')
        self.assertTrue((self.tree.parent / 'c/Cargo.toml').is_file())

    def test_untracked_repository_self_alias_is_not_copied_or_followed(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b = self.repo.parent / 'b'
        self.git_crate(b)
        (b / b.name).symlink_to(b, target_is_directory=True)
        self.prepare()
        snapshot = self.tree.parent / 'b'
        self.assertTrue((snapshot / 'lib.rs').is_file())
        self.assertFalse((snapshot / b.name).exists())
        self.assertTrue((b / b.name).is_symlink())

    def test_tracked_claude_skills_alias_is_omitted_on_snapshot_and_resume(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b = self.repo.parent / 'b'
        skills = b / '.agents/skills'
        skills.mkdir(parents=True)
        (skills / 'README.md').write_text('skills')
        alias = b / '.claude/skills'
        alias.parent.mkdir()
        alias.symlink_to('../.agents/skills', target_is_directory=True)
        self.git_crate(b)
        report = self.prepare()
        snapshot = self.tree.parent / 'b'
        self.assertFalse((snapshot / '.claude/skills').is_symlink())
        self.assertFalse((snapshot / '.claude/skills').exists())
        self.assertEqual((snapshot / '.agents/skills/README.md').read_text(), 'skills')
        self.assertEqual(self.prepare(), report)
        self.assertTrue(alias.is_symlink())

    def test_claude_skills_alias_cannot_point_outside_repository(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b = self.repo.parent / 'b'
        self.crate(b)
        (b / '.claude').mkdir()
        (b / '.claude/skills').symlink_to(self.repo, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            self.prepare()

    def test_internal_file_link_is_materialized_from_visible_snapshot_input(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b = self.repo.parent / 'b'
        (b / 'crates/b').mkdir(parents=True)
        (b / 'LICENSE').write_text('license')
        (b / 'crates/b/LICENSE').symlink_to('../../LICENSE')
        self.git_crate(b)
        report = self.prepare()
        copied = self.tree.parent / 'b/crates/b/LICENSE'
        self.assertFalse(copied.is_symlink())
        self.assertEqual(copied.read_text(), 'license')
        self.assertEqual(self.prepare(), report)
        copied.write_text('edited')
        self.assertEqual((b / 'LICENSE').read_text(), 'license')

    def test_file_link_to_ignored_input_is_rejected(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b = self.repo.parent / 'b'
        self.git_crate(b)
        (b / '.gitignore').write_text('private\n')
        (b / 'private').write_text('ignored')
        (b / 'LICENSE').symlink_to('private')
        with self.assertRaisesRegex(ValueError, '符号链接'):
            self.prepare()

    def test_snapshot_source_rejects_external_broken_and_source_links(self):
        module = importlib.import_module('rust_style_review_environment')
        for name, target in [('LICENSE', '../app/lib.rs'), ('NOTICE', 'missing'),
                             ('alias.rs', 'lib.rs'), ('Cargo.lock', 'lib.rs')]:
            with self.subTest(name=name):
                b = self.repo.parent / name
                self.crate(self.repo)
                self.crate(b)
                (b / name).symlink_to(target)
                with self.assertRaisesRegex(ValueError, '符号链接'):
                    module._snapshot_inputs(b)

    def test_tracked_or_external_links_remain_rejected(self):
        module = importlib.import_module('rust_style_review_environment')
        b = self.repo.parent / 'b'
        self.git_crate(b)
        alias = b / b.name
        alias.symlink_to(b, target_is_directory=True)
        self.git(b, 'add', b.name)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            list(module._files(b))
        self.git(b, 'reset', '--', b.name)
        alias.unlink()
        alias.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            list(module._files(b))

    def test_missing_source_names_original_path(self):
        self.crate(self.tree, '[dependencies]\nb={path="../missing"}\n')
        with self.assertRaisesRegex(ValueError, 'original/missing'):
            self.prepare()

    def test_main_worktree_ancestor_paths_preserve_edits_git_and_cargo_identity(self):
        module = importlib.import_module('rust_style_review_environment')
        self.git_crate(self.repo)
        self.git(self.repo, 'worktree', 'add', '--detach', str(self.tree), 'HEAD')
        manifest = ('[package]\nname="app"\nversion="0.1.0"\n[lib]\npath="lib.rs"\n'
                    '[dependencies]\nb={path="../../original/b"}\n')
        (self.tree / 'Cargo.toml').write_text(manifest)
        (self.tree / 'lib.rs').write_text('// retained integration repair\n')
        (self.tree / 'untracked.rs').write_text('// retained untracked repair\n')
        self.crate(self.repo.parent / 'b', '[lib]\npath="lib.rs"\n[dev-dependencies]\napp={path="../app"}\n')
        dependency_manifest = self.repo.parent / 'b/Cargo.toml'
        dependency_manifest.write_text(dependency_manifest.read_text().replace('name="fixture"', 'name="b"'))
        before = module._git_signature(self.tree)
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        self.assertEqual(module._git_signature(self.tree), before)
        self.assertEqual((self.tree / 'Cargo.toml').read_text(), manifest)
        self.assertEqual((self.tree / 'untracked.rs').read_text(), '// retained untracked repair\n')
        dependency = (self.tree.resolve() / '../../original/b').resolve()
        self.assertTrue(dependency.is_relative_to(self.tree.parent))
        self.assertEqual((dependency / '../app').resolve(), self.tree.resolve())
        self.assertIn(str(self.tree.resolve()).encode(), self.git(self.repo, 'worktree', 'list', '--porcelain'))
        self.assertEqual(manager.validate(), [])
        manager.prepare()
        outcome = subprocess.run(['cargo', 'metadata', '--offline', '--format-version=1',
                                  '--manifest-path', str(self.tree / 'Cargo.toml')],
                                 capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        projects = [item for item in json.loads(outcome.stdout)['packages'] if item['name'] == 'app']
        self.assertEqual(len(projects), 1)

        # A later integration must retain the earlier tree and retarget back-edges.
        next_tree = self.tree.parent / 'integration-v3-2'
        self.git(self.repo, 'worktree', 'add', '--detach', str(next_tree), 'HEAD')
        (next_tree / 'Cargo.toml').write_text(manifest)
        next_manager = module.DependencyRepairs(self.repo, next_tree, self.tree.parent)
        next_manager.prepare()
        self.assertNotEqual(next_tree.resolve(), self.tree.resolve())
        self.assertEqual((dependency / '../app').resolve(), next_tree.resolve())
        self.assertEqual((self.tree / 'lib.rs').read_text(), '// retained integration repair\n')

    def test_integration_mirror_exposes_transitive_dependencies_to_cargo_on_resume(self):
        module = importlib.import_module('rust_style_review_environment')
        self.git_crate(self.repo)
        self.git(self.repo, 'worktree', 'add', '--detach', str(self.tree), 'HEAD')
        b, c = self.repo.parent / 'b', self.repo.parent / 'c'
        self.crate(b)
        self.crate(c)
        for root, name, dependencies in (
                (self.tree, 'app', '[dependencies]\nb={path="../../original/b"}\n'),
                (b, 'b', '[dependencies]\nc={path="../c"}\n'),
                (c, 'c', '[dev-dependencies]\napp={path="../app"}\n')):
            (root / 'Cargo.toml').write_text(
                f'[package]\nname="{name}"\nversion="0.1.0"\n'
                '[workspace]\nmembers=["."]\n[lib]\npath="lib.rs"\n' + dependencies)
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        for phase in ('initial', 'resume', 'legacy-missing-alias'):
            with self.subTest(phase=phase):
                if phase == 'legacy-missing-alias':
                    # Older runs captured c but never exposed it in the
                    # integration mirror. Remove only this disposable alias;
                    # the edited snapshot and its accepted baseline remain.
                    (self.tree.resolve().parent / 'c').unlink()
                if phase != 'initial':
                    manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
                    manager.prepare()
                # Cargo preserves the manifest's lexical mirror path when
                # resolving b -> c, even though b itself is a snapshot symlink.
                visible_c = self.tree.resolve().parent / 'c'
                self.assertTrue((visible_c / 'Cargo.toml').is_file())
                self.assertTrue(visible_c.resolve().is_relative_to(self.tree.parent))
                self.assertEqual((visible_c / '../app').resolve(), self.tree.resolve())
                if phase != 'initial':
                    self.assertEqual((visible_c / 'lib.rs').read_text(), '// retained dependency repair\n')
                (visible_c / 'lib.rs').write_text('// retained dependency repair\n')
                outcome = subprocess.run(['cargo', 'metadata', '--offline', '--format-version=1',
                                          '--manifest-path', str(self.tree / 'Cargo.toml')],
                                         capture_output=True, text=True)
                self.assertEqual(outcome.returncode, 0, outcome.stderr)
                packages = json.loads(outcome.stdout)['packages']
                self.assertEqual(sorted(item['name'] for item in packages), ['app', 'b', 'c'])
                outcome = subprocess.run(['cargo', 'fmt', '--all', '--check', '--manifest-path',
                                          str(self.tree.resolve() / 'Cargo.toml')],
                                         capture_output=True, text=True)
                self.assertEqual(outcome.returncode, 0, outcome.stderr)
                self.assertEqual(manager.validate(), [])
                self.assertEqual((c / 'lib.rs').read_text(), '// original\n')

    def test_existing_runtime_directory_is_not_overwritten(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.crate(self.repo.parent / 'b')
        self.crate(self.tree.parent / 'b')
        with self.assertRaisesRegex(ValueError, '占用'):
            self.prepare()

    def test_dependency_target_paths_are_not_mistaken_for_dependencies(self):
        self.crate(self.tree, '[[test]]\nname="test"\npath="../missing.rs"\n')
        self.assertEqual(self.prepare(), {})

    def test_workspace_patch_and_multiline_inline_dependencies(self):
        self.crate(self.tree, '[workspace.dependencies]\nb={\npath="../b", # comment\n}\n[patch.crates-io]\nc={path="../c"}\n')
        self.crate(self.repo.parent / 'b')
        self.crate(self.repo.parent / 'c')
        self.assertEqual(len(self.prepare()), 2)

    def test_redundant_ancestor_dependency_paths_keep_private_topology_on_resume(self):
        # original/b/../../original/c and original/b/../c name the same crate.
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b, c = self.repo.parent / 'b', self.repo.parent / 'c'
        self.crate(b, '[dependencies]\nc={path="../../original/c"}\n')
        self.crate(c, '[dev-dependencies]\napp={path="../app"}\n')
        report = self.prepare()
        self.assertEqual(len(report), 2)
        copied_b = self.tree.parent / 'b'
        copied_c = copied_b / '../../original/c'
        self.assertTrue((copied_c / 'Cargo.toml').is_file())
        self.assertTrue(copied_c.resolve().is_relative_to(self.tree.parent))
        self.assertEqual((copied_c / '../app').resolve(), self.tree)
        (copied_c / 'lib.rs').write_text('// retained repair\n')
        self.assertEqual(self.prepare(), self.prepare())
        self.assertEqual((copied_c / 'lib.rs').read_text(), '// retained repair\n')
        self.assertEqual((c / 'lib.rs').read_text(), '// original\n')
        self.assertEqual((copied_b / 'Cargo.toml').read_text(), (b / 'Cargo.toml').read_text())

    def test_existing_snapshot_edits_survive_layout_upgrade(self):
        module = importlib.import_module('rust_style_review_environment')
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b, c = self.repo.parent / 'b', self.repo.parent / 'c'
        self.crate(b)
        self.crate(c)
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        copied = self.tree.parent / 'b'
        (copied / 'lib.rs').write_text('// retained repair\n')
        (copied / 'Cargo.toml').write_text(
            (copied / 'Cargo.toml').read_text() + '[dependencies]\nc={path="../../original/c"}\n')
        manager.prepare()
        record = next(item for item in manager.changes() if item['source'] == str(b))
        self.assertEqual((Path(record['base_tree']) / 'lib.rs').read_text(), '// original\n')
        self.assertEqual((Path(record['tree']) / 'lib.rs').read_text(), '// retained repair\n')

    def test_projected_snapshot_alias_cannot_be_retargeted_to_live_source(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        b, c = self.repo.parent / 'b', self.repo.parent / 'c'
        self.crate(b, '[dependencies]\nc={path="../../original/c"}\n')
        self.crate(c)
        self.prepare()
        alias = self.tree.parent / 'b'
        alias.unlink()
        alias.symlink_to(b)
        with self.assertRaisesRegex(ValueError, '映射被其他内容占用'):
            self.prepare()
        self.assertEqual(alias.resolve(), b)

    def test_existing_layout_directory_is_not_adopted_or_overwritten(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.crate(self.repo.parent / 'b', '[dependencies]\nc={path="../../original/c"}\n')
        self.crate(self.repo.parent / 'c')
        occupied = self.tree.parent / 'dependency-layout'
        occupied.mkdir()
        (occupied / 'data.txt').write_text('keep')
        with self.assertRaisesRegex(ValueError, '布局目录被占用'):
            self.prepare()
        self.assertEqual((occupied / 'data.txt').read_text(), 'keep')

    def test_projected_git_snapshots_keep_git_state_and_one_cargo_project_identity(self):
        module = importlib.import_module('rust_style_review_environment')
        self.crate(self.tree, '[lib]\npath="lib.rs"\n[dependencies]\nb={path="../b"}\n')
        b, c = self.repo.parent / 'b', self.repo.parent / 'c'
        self.git_crate(b)
        self.git_crate(c)
        manifests = [
            (self.tree, 'app', ''),
            (b, 'b', '[lib]\npath="lib.rs"\n[dependencies]\nc={path="../../original/c"}\n'),
            (c, 'c', '[lib]\npath="lib.rs"\n[dev-dependencies]\napp={path="../app"}\n')]
        for root, name, extra in manifests:
            manifest = root / 'Cargo.toml'
            manifest.write_text(manifest.read_text().replace('name="fixture"', f'name="{name}"') + extra)
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        self.assertEqual(manager.validate(), [])
        for name in ('b', 'c'):
            snapshot = self.tree.parent / name
            self.assertEqual(self.git(snapshot, 'rev-parse', 'HEAD'), self.git(self.repo.parent / name, 'rev-parse', 'HEAD'))
        outcome = subprocess.run(['cargo', 'metadata', '--offline', '--format-version=1',
                                  '--manifest-path', str(self.tree / 'Cargo.toml')],
                                 capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        projects = [item for item in json.loads(outcome.stdout)['packages'] if item['name'] == 'app']
        self.assertEqual(len(projects), 1)
        self.assertEqual(Path(projects[0]['manifest_path']).parent.resolve(), self.tree)

    def test_repairs_have_persistent_baseline_and_scope_validation(self):
        module = importlib.import_module('rust_style_review_environment')
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.crate(self.repo.parent / 'b')
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        before = manager.capture()
        copied = self.tree.parent / 'b'
        (copied / 'lib.rs').write_text('// fixed\n')
        self.assertNotEqual(manager.capture(), before)
        self.assertEqual(manager.validate(), [])
        record = manager.changes()[0]
        self.assertEqual(record['paths'], ['lib.rs'])
        self.assertEqual((Path(record['base_tree']) / 'lib.rs').read_text(), '// original\n')
        resumed = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        resumed.prepare()
        self.assertEqual(resumed.changes(), manager.changes())
        manifest = copied / 'Cargo.toml'
        manifest.write_text(manifest.read_text().replace('0.1.0', '0.2.0'))
        self.assertTrue(resumed.validate())

    def test_fixture_back_reference_resolves_to_current_integration_and_survives_resume(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.crate(self.repo)
        dependency = self.repo.parent / 'b'
        self.crate(dependency)
        self.crate(dependency / 'tests/fixtures/example',
                   '[dependencies]\napp={path="../../../../app"}\n')
        report = self.prepare()
        alias = self.tree.parent / 'app'
        self.assertEqual(len(report), 1)
        self.assertEqual(alias.resolve(), self.tree)
        self.assertEqual((self.tree.parent / 'b/tests/fixtures/example/../../../../app').resolve(), self.tree)
        self.prepare()
        new_tree = self.tree.parent / 'integration-v3-2'
        self.crate(new_tree, '[dependencies]\nb={path="../b"}\n')
        module = importlib.import_module('rust_style_review_environment')
        module.prepare_dependencies(self.repo, new_tree, self.tree.parent)
        self.assertEqual(alias.resolve(), new_tree)
        self.assertTrue((self.tree / 'Cargo.toml').exists())

    def test_back_reference_never_overwrites_unowned_paths(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.crate(self.repo)
        self.crate(self.repo.parent / 'b', '[dev-dependencies]\napp={path="../app"}\n')
        alias = self.tree.parent / 'app'
        self.crate(alias)
        with self.assertRaisesRegex(ValueError, '占用'):
            self.prepare()
        self.assertFalse(alias.is_symlink())

    def test_snapshot_cycles_are_visited_once(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.crate(self.repo.parent / 'b', '[dev-dependencies]\nc={path="../c"}\n')
        self.crate(self.repo.parent / 'c', '[dev-dependencies]\nb={path="../b"}\n')
        self.assertEqual(len(self.prepare()), 2)

    def test_cargo_metadata_sees_one_project_identity_through_back_reference(self):
        self.crate(self.tree, '[lib]\npath="lib.rs"\n[dependencies]\nb={path="../b"}\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text().replace('name="fixture"', 'name="app"'))
        self.crate(self.repo)
        dependency = self.repo.parent / 'b'
        self.crate(dependency, '[lib]\npath="lib.rs"\n[dev-dependencies]\napp={path="../app"}\n')
        manifest = dependency / 'Cargo.toml'
        manifest.write_text(manifest.read_text().replace('name="fixture"', 'name="b"'))
        self.prepare()
        outcome = subprocess.run(['cargo', 'metadata', '--offline', '--format-version=1',
                                  '--manifest-path', str(self.tree / 'Cargo.toml')],
                                 capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        packages = json.loads(outcome.stdout)['packages']
        projects = [package for package in packages if package['name'] == 'app']
        self.assertEqual(len(projects), 1)
        self.assertEqual(Path(projects[0]['manifest_path']).parent.resolve(), self.tree)

    def test_tampered_owned_alias_is_not_replaced_or_followed_to_original(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.crate(self.repo)
        self.crate(self.repo.parent / 'b', '[dev-dependencies]\napp={path="../app"}\n')
        self.prepare()
        alias = self.tree.parent / 'app'
        alias.unlink()
        alias.symlink_to(self.repo)
        with self.assertRaisesRegex(ValueError, '占用'):
            self.prepare()
        self.assertEqual(alias.resolve(), self.repo)

    def git(self, root, *args):
        return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.PIPE)

    def git_crate(self, root, remote='https://github.com/qubit-ltd/rs-b'):
        self.crate(root)
        self.git(root, 'init', '-q')
        self.git(root, 'config', 'user.name', 'Test')
        self.git(root, 'config', 'user.email', 'test@example.com')
        self.git(root, 'add', '.')
        self.git(root, 'commit', '-qm', 'base')
        self.git(root, 'remote', 'add', 'origin', remote)

    def config(self, name='b', remote='https://github.com/qubit-ltd/rs-b'):
        config = self.tree / '.infra/ci/local-path-dependencies.tsv'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'# dependencies\n../{name}\t{remote}\tmain\n')

    def test_configured_dependencies_are_git_snapshots_before_bootstrap(self):
        self.crate(self.tree)
        source = self.repo.parent / 'b'
        self.git_crate(source)
        (source / 'lib.rs').write_text('// original dirty\n')
        self.config()
        report = self.prepare()
        snapshot = self.tree.parent / 'b'
        self.assertEqual(len(report), 1)
        self.assertTrue((snapshot / '.git').exists())
        self.assertEqual(self.git(snapshot, 'rev-parse', '--show-toplevel').decode().strip(), str(snapshot))
        self.assertEqual((snapshot / 'lib.rs').read_text(), '// original dirty\n')
        self.assertEqual(self.git(snapshot, 'rev-parse', 'HEAD'), self.git(source, 'rev-parse', 'HEAD'))
        outcome = subprocess.run(['sh', '-c', 'test -e ../b/.git || exit 128'], cwd=self.tree)
        self.assertEqual(outcome.returncode, 0)

    def test_legacy_owned_plain_snapshot_is_upgraded_without_losing_repairs(self):
        module = importlib.import_module('rust_style_review_environment')
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        source = self.repo.parent / 'b'
        self.git_crate(source)
        snapshot = self.tree.parent / 'b'
        self.crate(snapshot)
        (snapshot / '.rust-review-dependency.json').write_text(json.dumps({'source': str(source)}))
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        (snapshot / 'lib.rs').write_text('// previous repair\n')
        resumed = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        resumed.prepare()
        self.assertTrue((snapshot / '.git').is_dir())
        self.assertEqual(resumed.changes()[0]['paths'], ['lib.rs'])
        self.assertEqual(resumed.validate(), [])

    def test_matching_bootstrap_clone_is_adopted_with_dirty_changes_against_head(self):
        module = importlib.import_module('rust_style_review_environment')
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        source = self.repo.parent / 'b'
        self.git_crate(source, 'git@github.com:qubit-ltd/rs-b.git')
        self.config()
        snapshot = self.tree.parent / 'b'
        subprocess.run(['git', 'clone', '-q', str(source), str(snapshot)], check=True)
        self.git(snapshot, 'remote', 'set-url', 'origin', 'https://github.com/qubit-ltd/rs-b')
        (snapshot / 'lib.rs').write_text('// bootstrap agent repair\n')
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        self.assertEqual(manager.validate(), [])
        self.assertEqual(manager.changes()[0]['paths'], ['lib.rs'])
        base = Path(manager.changes()[0]['base_tree'])
        self.assertEqual((base / 'lib.rs').read_text(), '// original\n')
        manager.prepare()
        self.assertEqual(manager.changes()[0]['paths'], ['lib.rs'])

    def test_wrong_origin_clone_is_not_adopted(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        source = self.repo.parent / 'b'
        self.git_crate(source)
        self.config()
        snapshot = self.tree.parent / 'b'
        subprocess.run(['git', 'clone', '-q', str(source), str(snapshot)], check=True)
        self.git(snapshot, 'remote', 'set-url', 'origin', 'https://github.com/other/rs-b')
        with self.assertRaisesRegex(ValueError, '占用|来源'):
            self.prepare()
        self.assertFalse((snapshot / '.rust-review-dependency.json').exists())

    def test_managed_git_signature_allows_cache_refresh_but_rejects_staging_flags(self):
        module = importlib.import_module('rust_style_review_environment')
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        self.git_crate(self.repo.parent / 'b')
        manager = module.DependencyRepairs(self.repo, self.tree, self.tree.parent)
        manager.prepare()
        snapshot = self.tree.parent / 'b'
        self.git(snapshot, 'status', '--short')
        self.git(snapshot, 'update-index', '--index-version', '4')
        self.assertEqual(manager.validate(), [])
        self.git(snapshot, 'update-index', '--assume-unchanged', 'lib.rs')
        self.assertTrue(manager.validate())

    def test_dangling_ownership_marker_is_not_overwritten(self):
        self.crate(self.tree, '[dependencies]\nb={path="../b"}\n')
        source = self.repo.parent / 'b'
        self.git_crate(source)
        snapshot = self.tree.parent / 'b'
        subprocess.run(['git', 'clone', '-q', str(source), str(snapshot)], check=True)
        marker = snapshot / '.rust-review-dependency.json'
        marker.symlink_to(self.root / 'missing-marker')
        with self.assertRaisesRegex(ValueError, '占用'):
            self.prepare()
        self.assertTrue(marker.is_symlink())

"""Project-owned source discovery needs no working Cargo/dependency environment."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rust_style_review_manifest import rust_files


class ManifestTests(unittest.TestCase):
    def test_all_owned_sources_and_untracked_fixtures_without_cargo(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            paths = ['src/lib.rs', 'other-member/src/lib.rs', 'fuzz/fuzz_targets/input.rs',
                     'fixtures/fail.rs', 'custom/entry.rs', 'vendor/third.rs',
                     'generated/output.rs', 'target/cache.rs', '.codex/copy.rs']
            for relative in paths:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('// fixture\n')
            (root / 'Cargo.toml').write_text('invalid manifest')
            original = subprocess.run
            def no_cargo(command, **kwargs):
                self.assertNotEqual(command[0], 'cargo')
                return original(command, **kwargs)
            with patch('rust_style_review_manifest.subprocess.run', side_effect=no_cargo):
                self.assertEqual(rust_files(root), sorted(paths[:5]))
                self.assertEqual(rust_files(root, scope=root / 'fuzz'), [paths[2]])
                self.assertEqual(rust_files(root, scope=root / 'custom/entry.rs'), [paths[4]])

    def test_symlinked_source_parent_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root / 'src').mkdir()
            (root / 'src/file.rs').write_text('// fixture')
            subprocess.run(['git', '-C', str(root), 'add', 'src/file.rs'], check=True)
            (root / 'src/file.rs').unlink()
            (root / 'src').rmdir()
            (root / 'outside').mkdir()
            (root / 'outside/file.rs').write_text('// other')
            (root / 'src').symlink_to(root / 'outside', target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'symbolic link'):
                rust_files(root)


if __name__ == '__main__':
    unittest.main()

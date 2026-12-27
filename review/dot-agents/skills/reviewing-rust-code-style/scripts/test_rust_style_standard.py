"""Remote main cache contract, exercised with disposable real Git repositories."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import rust_style_standard as standard


class StandardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='rust-standard-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / 'upstream'
        self.remote.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Cache Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.docs = self.remote / 'doc/style-standard'
        self.docs.mkdir(parents=True)
        for name in standard.REQUIRED:
            (self.docs / name).write_text('| 编号 | 主题 |\n| ORG-001 | Initial rule |\n')
        (self.docs / 'nested').mkdir()
        (self.docs / 'nested/extra.md').write_text('Additional standard\n')
        self.commit('first')
        self.cache = self.root / 'cache'

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.remote), *args], stderr=subprocess.DEVNULL).decode().strip()

    def commit(self, title):
        self.git('add', '.')
        self.git('commit', '-qm', title)
        return self.git('rev-parse', 'HEAD')

    def fetch(self):
        return standard.ensure_current(cache_root=self.cache, repository=str(self.remote))

    def test_first_fetch_and_every_use_checks_main_without_redownloading(self):
        original = standard._git
        calls = []
        def git(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)
        with patch.object(standard, '_git', side_effect=git):
            first = self.fetch()
            before = (first / 'rust-coding-standard.md').stat().st_mtime_ns
            second = self.fetch()
        self.assertEqual(first, second)
        self.assertEqual(before, (second / 'rust-coding-standard.md').stat().st_mtime_ns)
        self.assertEqual(sum('ls-remote' in call for call in calls), 2)
        self.assertEqual(sum('fetch' in call for call in calls), 1)
        self.assertEqual((first / 'nested/extra.md').read_text(), 'Additional standard\n')

    def test_main_update_publishes_new_complete_snapshot_and_preserves_old(self):
        old = self.fetch()
        (self.docs / 'rust-coding-standard.md').write_text('| ORG-001 | Updated rule |\n')
        (self.docs / 'nested/extra.md').unlink()
        commit = self.commit('change rule and remove document')
        current = self.fetch()
        self.assertNotEqual(old, current)
        self.assertIn(commit, str(current))
        self.assertIn('Updated rule', (current / 'rust-coding-standard.md').read_text())
        self.assertTrue((old / 'nested/extra.md').is_file())
        self.assertFalse((current / 'nested/extra.md').exists())

    def test_corrupt_missing_and_extra_cached_files_are_repaired(self):
        for damage in ('change', 'missing', 'extra'):
            with self.subTest(damage=damage):
                current = self.fetch()
                target = current / 'rust-file-header.md'
                if damage == 'missing':
                    target.unlink()
                elif damage == 'change':
                    target.write_text('damaged')
                else:
                    (current / 'extra.md').write_text('stale')
                repaired = self.fetch()
                self.assertEqual((repaired / target.name).read_bytes(), (self.docs / target.name).read_bytes())
                self.assertFalse((repaired / 'extra.md').exists())

    def test_remote_failure_never_uses_stale_cache(self):
        self.fetch()
        self.remote.rename(self.root / 'offline')
        with self.assertRaisesRegex(RuntimeError, 'Git|git|远程'):
            self.fetch()

    def test_incomplete_remote_never_replaces_last_good_snapshot(self):
        previous = self.fetch()
        (self.docs / 'rust-file-header.md').unlink()
        self.commit('broken publication')
        with self.assertRaisesRegex(RuntimeError, '缺少|完整'):
            self.fetch()
        self.assertTrue((previous / 'rust-file-header.md').is_file())

    def test_failed_download_preserves_previous_snapshot(self):
        previous = self.fetch()
        (self.docs / 'rust-file-header.md').write_text('updated')
        self.commit('update')
        original = standard._git
        def fail(*args, **kwargs):
            if 'fetch' in args:
                raise RuntimeError('download interrupted')
            return original(*args, **kwargs)
        with patch.object(standard, '_git', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                self.fetch()
        self.assertTrue((previous / 'rust-file-header.md').is_file())
        self.assertEqual((self.fetch() / 'rust-file-header.md').read_text(), 'updated')

    def test_concurrent_readers_get_complete_identical_snapshot(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(lambda _: self.fetch(), range(4)))
        self.assertEqual(len(set(paths)), 1)
        for path in paths:
            self.assertTrue(all((path / name).is_file() for name in standard.REQUIRED))

    def test_missing_document_linked_by_readme_rejects_incomplete_publication(self):
        previous = self.fetch()
        (self.docs / 'README.md').write_text('[Required validation](development-validation.md)\n')
        self.commit('missing linked standard')
        with self.assertRaisesRegex(RuntimeError, '缺少|完整'):
            self.fetch()
        self.assertTrue((previous / 'README.md').is_file())

    def test_development_cache_and_offline_fallback(self):
        with patch.object(standard.time, 'time', return_value=100000):
            path, status, checked = standard.development_snapshot(
                cache_root=self.cache, repository=str(self.remote))
        self.assertEqual((status, checked), ('current', 100000))
        self.remote.rename(self.root / 'offline')
        with patch.object(standard.time, 'time', return_value=100100):
            cached, status, _ = standard.development_snapshot(
                cache_root=self.cache, repository=str(self.remote))
        self.assertEqual((cached, status), (path, 'cached'))
        with patch.object(standard.time, 'time', return_value=200000):
            offline, status, checked = standard.development_snapshot(
                cache_root=self.cache, repository=str(self.remote))
            self.assertEqual((offline, status, checked), (path, 'offline', 100000))
            with self.assertRaises(RuntimeError):
                standard.development_snapshot(cache_root=self.cache,
                                              repository=str(self.remote),
                                              force_refresh=True)
        (path / 'rust-file-header.md').write_text('corrupt')
        with patch.object(standard.time, 'time', return_value=200000):
            with self.assertRaises(RuntimeError):
                standard.development_snapshot(cache_root=self.cache, repository=str(self.remote))

    def test_symlink_in_remote_is_rejected(self):
        (self.docs / 'linked.md').symlink_to('/etc/passwd')
        self.commit('unsafe tree')
        with self.assertRaisesRegex(RuntimeError, '普通文件|链接'):
            self.fetch()

    def test_malformed_manifest_is_repaired(self):
        current = self.fetch()
        (current.parent / 'manifest.json').write_text('[]')
        self.assertNotEqual(current, self.fetch())

    def test_snapshot_digest_covers_every_document(self):
        old = self.fetch()
        first = standard.snapshot_digest(old)
        (self.docs / 'rust-file-header.md').write_text('changed header')
        self.commit('only header')
        self.assertNotEqual(first, standard.snapshot_digest(self.fetch()))

    def test_snapshot_digest_covers_templates_stored_outside_the_docs(self):
        for name in ('copyright-headers/apache-2.0.txt', 'licenses/Apache-2.0.txt'):
            template = self.remote / 'templates' / name
            template.parent.mkdir(parents=True, exist_ok=True)
            template.write_text('Published template\n')
        revision = self.commit('publish source templates')
        old = self.fetch()
        self.assertIn(revision, str(old))
        self.assertEqual((old / 'templates/copyright-headers/apache-2.0.txt').read_text(),
                         'Published template\n')
        first = standard.snapshot_digest(old)

        template.write_text('Revised license template\n')
        self.commit('update only license template')
        current = self.fetch()
        self.assertNotEqual(first, standard.snapshot_digest(current))
        self.assertEqual((old / 'templates/licenses/Apache-2.0.txt').read_text(),
                         'Published template\n')
        self.assertEqual((current / 'templates/licenses/Apache-2.0.txt').read_text(),
                         'Revised license template\n')

    def test_cache_without_template_source_is_refetched(self):
        template = self.remote / 'templates/licenses/MIT.txt'
        template.parent.mkdir(parents=True)
        template.write_text('Published license\n')
        self.commit('add license template')
        old = self.fetch()

        (old / 'templates/licenses/MIT.txt').unlink()
        manifest_path = old.parent / 'manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest.pop('template_source')
        manifest['files'].pop('templates/licenses/MIT.txt')
        manifest_path.write_text(json.dumps(manifest))

        current = self.fetch()
        self.assertNotEqual(current, old)
        self.assertEqual((current / 'templates/licenses/MIT.txt').read_text(),
                         'Published license\n')

    def test_cached_symlink_is_repaired_without_writing_its_target(self):
        current = self.fetch()
        target = current / 'rust-file-header.md'
        victim = self.root / 'unrelated'
        victim.write_text('preserve')
        target.unlink()
        target.symlink_to(victim)
        repaired = self.fetch() / target.name
        self.assertEqual(victim.read_text(), 'preserve')
        self.assertFalse(repaired.is_symlink())
        self.assertEqual(repaired.read_bytes(), (self.docs / target.name).read_bytes())


if __name__ == '__main__':
    unittest.main()

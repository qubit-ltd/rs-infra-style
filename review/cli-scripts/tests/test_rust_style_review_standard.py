"""Both review consumers must bind all documents in the same upstream snapshot."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_standard as source
import rust_style_review_engine as engine
import rust_style_review as legacy
import rust_style_review_state as state


class StandardIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.docs = Path(self.temp.name) / 'docs'
        self.docs.mkdir()
        for name in ('README.md', 'rust-coding-standard.md', 'rust-file-header.md',
                     'readme-structure.md', 'development-validation.md'):
            (self.docs / name).write_text('| 编号 | 主题 |\n| ATTR-001 | Test rule |\n')
        self.addCleanup(patch.stopall)
        patch.object(source, '_run_snapshot', None, create=True).start()
        patch.object(source.standard, 'current_snapshot', return_value=self.docs).start()

    def test_resume_pins_original_standard_and_does_not_query_upstream(self):
        self.assertTrue(hasattr(source, 'save_snapshot'), '运行目录必须保留规范快照')
        metadata = {'repository': 'fixture', 'branch': 'main', 'commit': 'old', 'source': 'doc/style-standard'}
        (self.docs.parent / 'manifest.json').write_text(__import__('json').dumps(metadata))
        runtime = Path(self.temp.name) / 'run'
        runtime.mkdir()
        original = source.digest()
        source.save_snapshot(runtime)
        (self.docs / 'rust-coding-standard.md').write_text('| NEW-999 | New rule |\n')
        with patch.object(source.standard, 'current_snapshot', side_effect=AssertionError('resume 不应查询或采用最新规范')):
            source.prepare(runtime)
            self.assertEqual(source.digest(), original)
            self.assertEqual(state.rule_ids(), {'ATTR-001'})

    def test_engine_legacy_and_rule_index_use_remote_snapshot(self):
        self.assertEqual(Path(engine.RULES), self.docs / 'rust-coding-standard.md')
        self.assertEqual(Path(legacy.RULES), self.docs / 'rust-coding-standard.md')
        self.assertEqual(state.rule_ids(), {'ATTR-001'})

    def test_local_style_guidance_is_not_a_second_default_standard_source(self):
        home = Path(self.temp.name) / 'home'
        specs = home / '.agents/specs'
        specs.mkdir(parents=True)
        for name in ('rust-coding.mdc', 'rust-comment.mdc', 'rust-test.mdc'):
            (specs / name).write_text('Conflicting local standard')
        tree = Path(self.temp.name) / 'worker'
        tree.mkdir()
        with patch.object(Path, 'home', return_value=home):
            inputs = engine.install_inputs(tree)
        self.assertFalse(any(path.endswith('.mdc') for path in inputs))
        self.assertFalse(any(path.suffix == '.mdc' for path in legacy.input_sources()))

    def test_worker_inputs_include_all_documents_and_template_changes_invalidate_digest(self):
        tree = Path(self.temp.name) / 'worker'
        tree.mkdir()
        before = source.digest()
        inputs = engine.install_inputs(tree)
        for name in source.sources():
            self.assertIn('.codex/rust-style-rules/' + name.as_posix(), inputs)
        (self.docs / 'rust-file-header.md').write_text('changed authority')
        self.assertNotEqual(source.digest(), before)
        self.assertNotIn(before, engine.compatible_rules_digests())


if __name__ == '__main__':
    unittest.main()

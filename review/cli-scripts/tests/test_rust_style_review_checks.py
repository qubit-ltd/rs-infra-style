import importlib.util
import io
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'rust_style_review_checks.py'
sys.path.insert(0, str(SCRIPT.parent))


class FinalChecksTests(unittest.TestCase):
    def test_alignment_repair_uses_the_analyzer_copyright_suggestion_from_its_log(self):
        header = '// Copyright Example Authors\n// SPDX-License-Identifier: MIT'
        self.script("grep -q 'SPDX-License-Identifier: MIT' src/lib.rs || {\n"
                    f"  printf '%s\\n' 'src/lib.rs:1: header-template' '{header}'; exit 1;\n}}")
        calls = []

        def repair(command, log, prompt, env):
            calls.append(prompt)
            self.assertIn('DOC-001', prompt)
            self.assertIn('按日志中对应文件的完整建议文件头', prompt)
            diagnostic_log = next((self.runtime / 'logs').rglob('alignment-01.log'))
            self.assertIn(header, diagnostic_log.read_text())
            source = self.tree / 'src/lib.rs'
            source.write_text(header + '\n\n' + source.read_text())
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(calls), 1)

    def test_infra_revision_failure_is_environment_blocker_without_source_repair(self):
        self.script("echo '✅ Rust style operation completed successfully.'\n"
                    "echo '❌ rs-infra-tools: failed: main branch returned no revision'\nexit 1")
        calls = []
        result = self.finalize(lambda *args: calls.append(args) or subprocess.CompletedProcess(args[0], 0))
        self.assertFalse(result['ok'])
        self.assertEqual(calls, [])
        self.assertEqual(result['unresolved'][0]['kind'], 'environment')
        self.assertEqual(result['unresolved'][0]['reason'], 'infra-revision-resolution')
        self.assertFalse(any(item['name'] == 'syntax' for item in result['commands']))

    def test_infra_revision_failure_after_source_repair_stops_without_second_agent(self):
        self.script("if ! grep -q fixed src/lib.rs; then\n"
                    "  echo 'error: missing module'; exit 1\nfi\n"
                    "echo '✅ Rust style operation completed successfully.'\n"
                    "echo '❌ rs-infra-tools: failed: main branch returned no revision'\nexit 1")
        calls = []
        def repair(command, *args):
            calls.append(command)
            (self.tree / 'src/lib.rs').write_text('pub fn fixed() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result['unresolved'][0]['reason'], 'infra-revision-resolution')
        self.assertEqual(len([x for x in result['commands'] if x['name'] == 'alignment']), 2)
        self.assertIn('src/lib.rs', result['changed_paths'])

    def test_missing_prepared_sdk_is_environment_blocker_without_source_repair(self):
        manifest = self.runtime / 'sdk/forgecad-sdk-prepared.json'
        self.script("echo 'error: failed to run custom build command for `native-project`'\n"
                    f"echo 'cargo:rerun-if-changed={manifest}'\n"
                    "echo 'CMake Error at CMakeLists.txt:41 (message):'\n"
                    "echo '  Prepared SDK input verification failed: SDK_INPUT_REJECTED: fixed prepared'\n"
                    "echo '  manifest missing'\nexit 1")
        calls = []
        result = self.finalize(lambda *args: calls.append(args) or subprocess.CompletedProcess(args[0], 0))
        self.assertFalse(result['ok'])
        self.assertEqual(len(calls), 0, '缺少外部 SDK 时不能反复重写源码或尝试替代库')
        blocker = result['unresolved'][0]
        self.assertEqual(blocker['kind'], 'environment')
        self.assertEqual(blocker['reason'], 'missing-native-sdk-input')
        self.assertIn(str(manifest), blocker['missing_paths'])
        self.assertFalse(any(item['name'] == 'syntax' for item in result['commands']))

    def test_custom_build_signatures_include_cmake_root_cause(self):
        self.runtime.mkdir()
        logs = []
        for index, reason in enumerate(('fixed prepared manifest missing', 'SDK target mismatch')):
            log = self.runtime / f'cmake-{index}.log'
            log.write_text('error: failed to run custom build command for `native-project`\n'
                           'CMake Error at CMakeLists.txt:41 (message):\n'
                           f'  Prepared SDK input verification failed: SDK_INPUT_REJECTED: {reason}\n\n')
            logs.append(log)
        self.assertNotEqual(*(self.checks._failure_signature(log, self.tree) for log in logs))

    def test_alignment_runs_in_nested_rust_project_directory(self):
        nested = self.tree / 'rust'
        nested.mkdir()
        for name in ('src', 'Cargo.toml', '.infra'):
            (self.tree / name).rename(nested / name)
        result = self.finalize(paths=['rust/src/lib.rs'])
        self.assertTrue(result['ok'], result)
        record = next(item for item in result['commands'] if item['name'] == 'alignment')
        self.assertEqual(record['cwd'], str(nested))

    def test_alignment_runs_each_independent_nested_project(self):
        nested = self.tree / 'rust'
        nested.mkdir()
        for name in ('src', 'Cargo.toml', '.infra'):
            (self.tree / name).rename(nested / name)
        other = self.tree / 'other'
        (other / 'src').mkdir(parents=True)
        (other / 'src/lib.rs').write_text('pub fn other() {}\n')
        (other / 'Cargo.toml').write_text('[package]\nname="other"\nedition="2024"\n')
        (other / '.infra/bin').mkdir(parents=True)
        script = other / '.infra/bin/align-ci.sh'
        script.write_text('#!/bin/sh\nexit 0\n')
        script.chmod(0o755)
        result = self.finalize(paths=['rust/src/lib.rs', 'other/src/lib.rs'])
        self.assertTrue(result['ok'], result)
        directories = {x['cwd'] for x in result['commands'] if x['name'] == 'alignment'}
        self.assertEqual(directories, {str(nested), str(other)})

    def test_identical_diagnostics_in_distinct_alignment_roots_get_separate_repairs(self):
        nested = self.tree / 'rust'
        nested.mkdir()
        for name in ('src', 'Cargo.toml', '.infra'):
            (self.tree / name).rename(nested / name)
        other = self.tree / 'other'
        (other / 'src').mkdir(parents=True)
        (other / 'src/lib.rs').write_text('pub fn other() {}\n')
        (other / 'Cargo.toml').write_text('[package]\nname="other"\nedition="2024"\n')
        (other / '.infra/bin').mkdir(parents=True)
        body = '#!/bin/sh\ntest -f src/fixed.rs || { echo "error: missing helper"; exit 1; }\n'
        for root in (nested, other):
            script = root / '.infra/bin/align-ci.sh'
            script.write_text(body)
            script.chmod(0o755)
        calls = []
        def repair(command, *args):
            root = (other, nested)[len(calls)]
            calls.append(root)
            (root / 'src/fixed.rs').write_text('pub fn fixed() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair, paths=['rust/src/lib.rs', 'other/src/lib.rs'])
        self.assertTrue(result['ok'], result)
        self.assertEqual(calls, [other, nested])

    def test_alignment_accepts_exact_cross_directory_test_relocation(self):
        old, target = 'src/tests/old_tests.rs', 'tests/retained_tests.rs'
        (self.tree / old).parent.mkdir(parents=True)
        (self.tree / old).write_text('#[test]\nfn test_preserved() {}\n')
        (self.tree / target).parent.mkdir(parents=True)
        self.script(f'test -f {target} || exit 1')
        def repair(command, log, prompt, env):
            (self.tree / old).rename(self.tree / target)
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair, paths=[old])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})

    def test_alignment_accepts_owner_file_rename_and_preserves_removed_path(self):
        self.script('test -f src/new.rs || exit 1')
        def repair(command, log, prompt, env):
            self.assertIn('同目录改名', prompt)
            (self.tree / 'src/lib.rs').rename(self.tree / 'src/new.rs')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertIn('src/lib.rs', result['changed_paths'])
        self.assertIn('src/new.rs', result['changed_paths'])
        self.assertEqual(result['relocations'], {'src/lib.rs': 'src/new.rs'})

    def test_alignment_accepts_duplicate_source_preserved_in_same_named_module_directory(self):
        old = 'src/event/phase.rs'
        target = 'src/event/phase/phase.rs'
        facade = self.tree / 'src/event/phase_mod.rs'
        original = ('/// Event lifecycle phase.\n'
                    '#[derive(Clone, Copy, Debug)]\n'
                    'pub enum Phase { Started, Finished }\n'
                    'impl Phase { pub fn as_str(self) -> &\'static str { "phase" } }\n')
        old_file = self.tree / old
        nested_file = self.tree / target
        old_file.parent.mkdir(parents=True)
        old_file.write_text(original)
        nested_file.parent.mkdir()
        nested_file.write_text(original)
        self.script(f'test ! -e {old} && test -f {facade.relative_to(self.tree)} || exit 1')

        def repair(command, *args):
            old_file.unlink()
            facade.write_text('#[path = "phase/phase.rs"]\nmod phase_type;\npub use phase_type::Phase;\n')
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})
        self.assertIn(old, result['changed_paths'])

    def test_alignment_accepts_formatted_move_into_same_named_module_directory(self):
        old = 'src/async_resolving_service_provider.rs'
        target = 'src/async_resolving_service_provider/async_resolving_service_provider.rs'
        source = ('/// Resolver description.\n'
                  'pub struct AsyncResolvingServiceProvider { value: usize }\n'
                  'impl AsyncResolvingServiceProvider { pub fn value(&self) -> usize { self.value } }\n')
        old_file = self.tree / old
        old_file.write_text(source)
        nested_file = self.tree / target
        nested_file.parent.mkdir()
        nested_file.write_text('')
        self.script(f'test ! -e {old} && test -f {target} || exit 1')

        def repair(command, *args):
            old_file.rename(nested_file)
            nested_file.write_text(nested_file.read_text().replace(
                'pub fn value(&self) -> usize { self.value }',
                'pub fn value(&self) -> usize {\n        self.value\n    }'))
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})
        self.assertIn(old, result['changed_paths'])

    def test_alignment_accepts_owner_rename_with_small_formatting_change(self):
        self.script('test -f src/new.rs || exit 1')
        def repair(command, *args):
            destination = self.tree / 'src/new.rs'
            (self.tree / 'src/lib.rs').rename(destination)
            destination.write_text(destination.read_text().replace('pub fn f() {}', 'pub fn f() { }'))
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {'src/lib.rs': 'src/new.rs'})

    def test_alignment_accepts_trait_move_into_existing_module_file_when_displaced_file_is_preserved(self):
        old = 'src/stateful_bi_predicate_trait.rs'
        target = 'src/stateful_bi_predicate.rs'
        displaced = 'src/stateful_bi_predicate_module.rs'
        (self.tree / old).write_text('pub trait StatefulBiPredicate { fn test(&self); }\n')
        (self.tree / target).write_text('pub mod adapters;\npub use adapters::*;\n')
        self.script(f'test -f {target} && test ! -f {old} || exit 1')

        def repair(command, *args):
            (self.tree / target).rename(self.tree / displaced)
            (self.tree / old).rename(self.tree / target)
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})
        self.assertEqual((self.tree / target).read_text(),
                         'pub trait StatefulBiPredicate { fn test(&self); }\n')
        self.assertEqual((self.tree / displaced).read_text(),
                         'pub mod adapters;\npub use adapters::*;\n')

    def test_alignment_accepts_nested_trait_move_when_displaced_module_retargets_it(self):
        old = 'src/codec/codec/codec_trait.rs'
        target = 'src/codec/codec/codec.rs'
        displaced = 'src/codec/codec/codec_module.rs'
        module = self.tree / target
        (self.tree / old).parent.mkdir(parents=True)
        (self.tree / old).write_text('pub trait Codec {}\n')
        module.write_text('mod codec_trait;\npub use codec_trait::Codec;\n')
        self.script(f'grep -q "^pub trait Codec" {target} || {{ echo "error: codec owner"; exit 1; }}')

        def repair(command, *args):
            module.rename(self.tree / displaced)
            (self.tree / old).rename(module)
            (self.tree / displaced).write_text('mod codec;\npub use codec::Codec;\n')
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old, target])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})
        self.assertIn('pub trait Codec', module.read_text())
        self.assertEqual((self.tree / displaced).read_text(),
                         'mod codec;\npub use codec::Codec;\n')

    def test_alignment_rejects_nested_trait_move_when_displaced_module_loses_reexport(self):
        old = 'src/codec/codec/codec_trait.rs'
        target = 'src/codec/codec/codec.rs'
        displaced = 'src/codec/codec/codec_module.rs'
        module = self.tree / target
        (self.tree / old).parent.mkdir(parents=True)
        (self.tree / old).write_text('pub trait Codec {}\n')
        module.write_text('mod codec_trait;\npub use codec_trait::Codec;\n')
        self.script(f'grep -q "^pub trait Codec" {target} || {{ echo "error: codec owner"; exit 1; }}')

        def repair(command, *args):
            module.rename(self.tree / displaced)
            (self.tree / old).rename(module)
            (self.tree / displaced).write_text('mod codec;\n')
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old, target])
        self.assertFalse(result['ok'])
        self.assertTrue(any(item.get('kind') == 'scope' for item in result['unresolved']))

    def test_alignment_accepts_type_owner_move_when_displaced_module_file_is_preserved(self):
        old = 'src/value_codec_registration_type.rs'
        target = 'src/value_codec_registration.rs'
        displaced = 'src/value_codec_registration_macros.rs'
        (self.tree / old).write_text('pub struct ValueCodecRegistration;\n')
        (self.tree / target).write_text('#[macro_export]\nmacro_rules! register_codec { () => {}; }\n')
        self.script(f'test -f {target} && test -f {displaced} && test ! -e {old} || exit 1')

        def repair(command, *args):
            (self.tree / target).rename(self.tree / displaced)
            (self.tree / old).rename(self.tree / target)
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})
        self.assertIn('ValueCodecRegistration', (self.tree / target).read_text())
        self.assertIn('register_codec', (self.tree / displaced).read_text())

    def test_alignment_accepts_type_owner_move_when_displaced_file_preexisted(self):
        moves = [
            ('src/value_codec_registration_type.rs',
             'src/value_codec_registration.rs',
             'src/value_codec_registration_macros.rs',
             'pub struct ValueCodecRegistration;\n'),
            ('src/value_bytes_codec_registration_factory_type.rs',
             'src/value_bytes_codec_registration_factory.rs',
             'src/value_bytes_codec_registration_factory_inventory.rs',
             'pub struct ValueBytesCodecRegistrationFactory;\n'),
        ]
        for old, target, displaced, declaration in moves:
            original_module = f'// preserved module for {target}\n'
            (self.tree / old).write_text(declaration)
            (self.tree / target).write_text(original_module)
            (self.tree / displaced).write_text(original_module)
        self.script(' && '.join(
            f'test -f {target} && test -f {displaced} && test ! -e {old}'
            for old, target, displaced, _ in moves))

        def repair(command, *args):
            for old, target, _, _ in moves:
                (self.tree / target).unlink()
                (self.tree / old).rename(self.tree / target)
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old for old, _, _, _ in moves])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target for old, target, _, _ in moves})
        for _, target, displaced, _ in moves:
            self.assertEqual((self.tree / displaced).read_text(),
                             f'// preserved module for {target}\n')

    def test_alignment_accepts_nested_module_implementation_promoted_to_parent(self):
        old = 'src/transcode_decode_error/transcode_decode_error.rs'
        target = 'src/transcode_decode_error.rs'
        compatibility = 'src/transcode_decode_error/error.rs'
        (self.tree / 'src/transcode_decode_error').mkdir()
        (self.tree / target).write_text(
            'mod transcode_decode_error;\n'
            'pub use transcode_decode_error::{TranscodeDecodeError, TranscodeDecodeErrorOf};\n')
        (self.tree / old).write_text(
            'pub struct TranscodeDecodeError;\n'
            'pub type TranscodeDecodeErrorOf<C> = Result<C, ()>;\n')
        self.script(f'test -f {target} && test -f {compatibility} && test ! -e {old} || exit 1')

        def repair(command, *args):
            (self.tree / target).write_text((self.tree / old).read_text())
            (self.tree / old).unlink()
            (self.tree / compatibility).write_text(
                'pub use super::{TranscodeDecodeError, TranscodeDecodeErrorOf};\n')
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old, target])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})
        self.assertIn('TranscodeDecodeErrorOf', (self.tree / target).read_text())

    def test_alignment_rejects_trait_move_that_discards_existing_module_file(self):
        old = 'src/stateful_bi_predicate_trait.rs'
        target = 'src/stateful_bi_predicate.rs'
        (self.tree / old).write_text('pub trait StatefulBiPredicate { fn test(&self); }\n')
        (self.tree / target).write_text('pub mod adapters;\npub use adapters::*;\n')
        self.script(f'test -f {target} && test ! -f {old} || exit 1')

        def repair(command, *args):
            (self.tree / old).replace(self.tree / target)
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old])
        self.assertFalse(result['ok'])
        self.assertIn(old, str(result['unresolved']))

    def test_alignment_accepts_module_tree_relocation_with_public_facade_and_child_files(self):
        old_root = 'src/hex_codec.rs'
        new_root = 'src/hex.rs'
        old_child = 'src/hex_codec/hex_codec.rs'
        new_child = 'src/hex/hex_codec.rs'
        old_helper = 'src/hex_codec/internal.rs'
        new_helper = 'src/hex/internal.rs'
        (self.tree / 'src/hex_codec').mkdir()
        (self.tree / old_root).write_text('mod hex_codec;\npub use hex_codec::HexCodec;\n')
        (self.tree / old_child).write_text('pub struct HexCodec;\n')
        helper_source = ''.join(
            f'pub(crate) fn value_{index}() -> bool {{ true }}\n' for index in range(30))
        (self.tree / old_helper).write_text(helper_source)
        self.script(f'test -f {new_root} && test -f {new_child} && test -f {new_helper} && '
                    f'test ! -e {old_root} && test ! -e {old_child} && '
                    f'test ! -e {old_helper} || exit 1')

        def repair(command, *args):
            (self.tree / old_root).rename(self.tree / new_root)
            (self.tree / 'src/hex_codec').rename(self.tree / 'src/hex')
            helper = self.tree / new_helper
            helper.write_text(helper.read_text().replace('value_29() -> bool { true }',
                                                        'value_29() -> bool { true } // aligned'))
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old_root, old_child, old_helper])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {
            old_root: new_root, old_child: new_child, old_helper: new_helper})

    def test_alignment_cannot_disguise_removal_as_unrelated_new_source(self):
        self.script('exit 1')
        def repair(command, *args):
            (self.tree / 'src/lib.rs').unlink()
            (self.tree / 'src/new.rs').write_text('pub fn unrelated() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertIn('src/lib.rs', str(result['unresolved']))

    def test_alignment_owner_rename_cannot_overwrite_existing_destination(self):
        (self.tree / 'src/new.rs').write_text('pub fn existing() {}\n')
        self.script('exit 1')
        def repair(command, *args):
            (self.tree / 'src/lib.rs').replace(self.tree / 'src/new.rs')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertIn('src/lib.rs', str(result['unresolved']))

    def test_alignment_accepts_module_entry_rename_with_explicit_child_paths(self):
        (self.tree / 'src/tests.rs').write_text(
            '//! Unit-test modules.\n#[cfg(test)]\nmod process_tests;\nmod transport;\n')
        self.script('test -f src/source_tests.rs || exit 1')
        def repair(command, *args):
            (self.tree / 'src/tests.rs').rename(self.tree / 'src/source_tests.rs')
            (self.tree / 'src/source_tests.rs').write_text(
                '//! Unit-test modules.\n#[cfg(test)]\n#[path="tests/process_tests.rs"]\n'
                'mod process_tests;\n#[path="tests/transport.rs"]\nmod transport;\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair, paths=['src/tests.rs'])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {'src/tests.rs': 'src/source_tests.rs'})
        self.assertIn('src/tests.rs', result['changed_paths'])

    def test_alignment_accepts_duplicate_module_entry_consolidation(self):
        (self.tree / 'src/tests/transport').mkdir(parents=True)
        old, target = 'src/tests/transport.rs', 'src/tests/transport/mod.rs'
        (self.tree / old).write_text('//! Transport modules.\nmod internal;\n')
        (self.tree / target).write_text('//! Private transport contracts.\nmod internal;\n')
        self.script('test ! -f src/tests/transport.rs || exit 1')
        def repair(command, *args):
            (self.tree / old).unlink()
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair, paths=[old])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})
        self.assertIn(old, result['changed_paths'])
        self.assertIn(target, result['changed_paths'])

    def test_alignment_accepts_main_entry_consolidated_into_sibling_mod(self):
        directory = self.tree / 'tests/process'
        directory.mkdir(parents=True)
        old, target = 'tests/process/main.rs', 'tests/process/mod.rs'
        content = 'mod batch_process_tests;\nmod impls;\n'
        (self.tree / old).write_text(content)
        (self.tree / target).write_text(content + 'mod process_entry_tests;\n')
        self.script('test ! -f tests/process/main.rs || exit 1')

        def repair(command, *args):
            (self.tree / old).unlink()
            (self.tree / 'tests/process_tests.rs').write_text('mod process;\n')
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old, target])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['relocations'], {old: target})

    def test_alignment_rejects_main_entry_consolidation_that_drops_module(self):
        directory = self.tree / 'tests/process'
        directory.mkdir(parents=True)
        old, target = 'tests/process/main.rs', 'tests/process/mod.rs'
        (self.tree / old).write_text('mod batch_process_tests;\nmod impls;\n')
        (self.tree / target).write_text('mod batch_process_tests;\n')
        self.script('test ! -f tests/process/main.rs || exit 1')

        def repair(command, *args):
            (self.tree / old).unlink()
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair, paths=[old, target])
        self.assertFalse(result['ok'])
        self.assertIn(old, str(result['unresolved']))

    def test_alignment_module_entry_consolidation_cannot_drop_code_or_configuration(self):
        old, target = 'src/tests/transport.rs', 'src/tests/transport/mod.rs'
        (self.tree / 'src/tests/transport').mkdir(parents=True)
        for original in ('mod internal;\nmod other;\n',
                         '#[cfg(feature="special")]\nmod internal;\n',
                         'mod internal;\n#[test]\nfn test_contract() {}\n'):
            with self.subTest(original=original):
                (self.tree / old).write_text(original)
                (self.tree / target).write_text('mod internal;\n')
                self.script('exit 1')
                def repair(command, *args):
                    (self.tree / old).unlink()
                    return subprocess.CompletedProcess(command, 0)
                result = self.finalize(repair, paths=[old, target])
                self.assertFalse(result['ok'])
                self.assertIn(old, str(result['unresolved']))

    def test_alignment_module_entry_consolidation_cannot_overwrite_different_counterpart(self):
        old, target = 'src/tests/transport.rs', 'src/tests/transport/mod.rs'
        (self.tree / 'src/tests/transport').mkdir(parents=True)
        (self.tree / old).write_text('mod internal;\n')
        (self.tree / target).write_text('mod other;\n')
        self.script('exit 1')
        def repair(command, *args):
            (self.tree / target).write_text((self.tree / old).read_text())
            (self.tree / old).unlink()
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair, paths=[old, target])
        self.assertFalse(result['ok'])
        self.assertIn(old, str(result['unresolved']))

    def test_alignment_still_rejects_non_rust_file_removal(self):
        (self.tree / 'README.md').write_text('keep documentation\n')
        self.script('exit 1')
        def repair(command, *args):
            (self.tree / 'README.md').unlink()
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertIn('README.md', str(result['unresolved']))

    def test_missing_alignment_entry_reports_environment_without_agent(self):
        self.align.unlink()
        result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertTrue(any(x['kind'] == 'environment' for x in result['unresolved']))
        self.assertFalse(result['commands'])

    def test_root_alignment_entry_takes_precedence_over_nested_wrapper(self):
        nested = self.tree / 'nested'
        (nested / 'src').mkdir(parents=True)
        (nested / 'src/lib.rs').write_text('pub fn nested() {}\n')
        (nested / 'Cargo.toml').write_text('[package]\nname="nested"\nedition="2024"\n')
        (nested / '.infra/bin').mkdir(parents=True)
        script = nested / '.infra/bin/align-ci.sh'
        script.write_text('#!/bin/sh\nexit 23\n')
        script.chmod(0o755)
        result = self.finalize(paths=['nested/src/lib.rs'])
        self.assertTrue(result['ok'], result)
        records = [x for x in result['commands'] if x['name'] == 'alignment']
        self.assertEqual([x['cwd'] for x in records], [str(self.tree)])

    def test_alignment_rejects_unpaired_source_removal(self):
        self.script('exit 1')
        def repair(command, *args):
            (self.tree / 'src/lib.rs').unlink()
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertIn('src/lib.rs', str(result['unresolved']))

    def test_alignment_can_synchronize_paired_ui_snapshot(self):
        (self.tree / 'src/lib.stderr').write_text('error: expected\n --> src/lib.rs:1:1\n')
        self.script("sed -i 's/:1:1/:2:1/' src/lib.stderr")
        result = self.finalize(paths=['src/lib.rs', 'src/lib.stderr'])
        self.assertTrue(result['ok'], result)
        self.assertIn('src/lib.stderr', result['changed_paths'])

    def test_alignment_rejects_unrelated_diagnostic_snapshot(self):
        self.script("printf 'error: unrelated\\n' > unrelated.stderr")
        result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertIn('unrelated.stderr', str(result['unresolved']))

    def test_repository_scope_alignment_preserves_arbitrary_project_repairs(self):
        (self.tree / 'src/old.rs').write_text('pub fn old() {}\n')
        self.script('test -f guide.md && test ! -f src/old.rs || exit 1')
        calls = []

        def repair(command, log, prompt, env):
            calls.append(prompt)
            (self.tree / 'guide.md').write_text('Updated project structure.\n')
            (self.tree / 'src/old.rs').unlink()
            manifest = self.tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text().replace('version="0.1.0"', 'version="0.2.0"'))
            return subprocess.CompletedProcess(command, 0)

        result = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
            run_codex=repair, repository_scope=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(calls), 1)
        self.assertTrue({'guide.md', 'src/old.rs', 'Cargo.toml'}.issubset(result['changed_paths']))
        self.assertNotIn('不得直接删除文件', calls[0])
        self.assertNotIn('不得改包名、包版本', calls[0])

    def test_repository_scope_writeback_validation_retains_deleted_and_nonrust_paths(self):
        (self.tree / 'guide.md').write_text('Project guide.\n')
        result = self.checks.finalize_style(self.tree, self.runtime,
            ['src/lib.rs', 'src/deleted.rs', 'guide.md'],
            run_codex=self.no_repair, alignment=False, allow_repair=False, repository_scope=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(set(result['changed_paths']), {'src/lib.rs', 'src/deleted.rs', 'guide.md'})

    def test_repository_scope_syntax_agent_can_make_related_project_changes(self):
        (self.tree / 'src/lib.rs').write_text('fn broken( {')
        calls = []

        def repair(command, log, prompt, env):
            calls.append(prompt)
            (self.tree / 'src/lib.rs').write_text('pub fn fixed() {}\n')
            (self.tree / 'guide.md').write_text('Repaired source layout.\n')
            return subprocess.CompletedProcess(command, 0)

        result = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
            run_codex=repair, alignment=False, repository_scope=True)
        self.assertTrue(result['ok'], result)
        self.assertIn('guide.md', result['changed_paths'])
        self.assertNotIn('不得修改 Cargo.toml/Cargo.lock 或其他非 Rust 文件', calls[0])

    def test_repository_scope_still_rejects_scheduler_input_changes(self):
        self.script('mkdir -p .codex; echo changed > .codex/review-input')
        result = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
            run_codex=self.no_repair, repository_scope=True)
        self.assertFalse(result['ok'])
        self.assertIn('.codex/review-input', str(result['unresolved']))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tree = Path(self.temp.name) / 'tree'
        self.tree.mkdir()
        self.runtime = Path(self.temp.name) / 'runtime'
        (self.tree / 'src').mkdir()
        (self.tree / 'src/lib.rs').write_text('use dependency_that_does_not_exist::Thing;\nmod absent;\npub fn f() {}\n')
        (self.tree / 'Cargo.toml').write_text('[package]\nname="fixture"\nversion="0.1.0"\nedition="2024"\n')
        (self.tree / '.infra/bin').mkdir(parents=True)
        self.align = self.tree / '.infra/bin/align-ci.sh'
        self.script('exit 0')
        spec = importlib.util.spec_from_file_location('checks', SCRIPT)
        self.checks = importlib.util.module_from_spec(spec)
        if SCRIPT.exists():
            spec.loader.exec_module(self.checks)

    def script(self, body):
        self.align.write_text('#!/bin/sh\n' + body + '\n')
        self.align.chmod(0o755)

    def finalize(self, repair=None, paths=None):
        self.assertTrue(hasattr(self.checks, 'finalize_style'), 'finalize_style 尚未实现')
        return self.checks.finalize_style(self.tree, self.runtime,
            paths if paths is not None else ['src/lib.rs'], run_codex=repair or self.no_repair)

    def no_repair(self, *args):
        self.fail('不应请求修复')

    def test_target_relocation_survives_resume_with_old_contract(self):
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '\n[[test]]\nname="moved"\npath="old.rs"\n')
        self.script('echo "error: missing target"; exit 1')
        self.finalize(lambda *args: subprocess.CompletedProcess(args[0], 1))
        manifest.write_text(manifest.read_text().replace('path="old.rs"', 'path="src/lib.rs"'))
        self.script('exit 0')
        report = self.finalize()
        self.assertTrue(report['ok'], report)
        self.assertIn('Cargo.toml', report['dependency_paths'])

    def test_target_relocation_cannot_remove_targets_or_disable_tests(self):
        original = '[package]\nname="fixture"\n[[test]]\nname="moved"\npath="old.rs"\n'
        contract = self.checks._manifest_contract(original)
        for text in (original.replace('path="old.rs"', 'path="../outside.rs"'),
                     original.replace('path="old.rs"', 'path="missing.rs"'),
                     original.replace('path="old.rs"', 'path="src/lib.rs"\ntest=false'),
                     '[package]\nname="fixture"\n'):
            (self.tree / 'Cargo.toml').write_text(text)
            self.assertFalse(self.checks._manifest_matches(self.tree, 'Cargo.toml', contract))

    def test_safe_target_registrations_and_reordering_survive_old_contract_resume(self):
        manifest = self.tree / 'Cargo.toml'
        old = manifest.read_text() + '\n[[test]]\nname="existing"\npath="tests/existing.rs"\n'
        manifest.write_text(old)
        (self.tree / 'tests').mkdir()
        (self.tree / 'tests/existing.rs').write_text('#[test] fn existing() {}\n')
        self.script('echo "error: incomplete registrations"; exit 1')
        self.finalize(lambda *args: subprocess.CompletedProcess(args[0], 1))
        extras = ''
        for kind, directory in [('test', 'tests'), ('bench', 'benches'), ('example', 'examples')]:
            target = self.tree / directory / 'nested/new.rs'
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('fn main() {}\n')
            extras += f'\n[[{kind}]]\nname="new_{kind}"\npath="{directory}/nested/new.rs"\n'
            if kind == 'bench':
                extras += 'harness=false\n'
        manifest.write_text(old.split('[[test]]')[0] + extras + '\n[[test]]\nname="existing"\npath="tests/existing.rs"\n')
        self.script('exit 0')
        report = self.finalize()
        self.assertTrue(report['ok'], report)
        self.assertIn('Cargo.toml', report['dependency_paths'])

    def test_registration_rejects_missing_paths_duplicates_and_disabling_existing_tests(self):
        manifest = self.tree / 'Cargo.toml'
        original = manifest.read_text() + '\n[[test]]\nname="existing"\npath="tests/existing.rs"\n'
        contract = self.checks._manifest_contract(original)
        (self.tree / 'tests').mkdir()
        (self.tree / 'tests/existing.rs').write_text('#[test] fn existing() {}\n')
        (self.tree / 'tests/new.rs').write_text('#[test] fn added() {}\n')
        for extra in ('name="new"\npath="tests/missing.rs"',
                      'name="existing"\npath="tests/new.rs"',
                      'name="new"\npath="src/lib.rs"',
                      'name="new"\npath="../escape.rs"',
                      'name="new"\npath="tests/new.rs"\nharness=false'):
            manifest.write_text(original + '\n[[test]]\n' + extra + '\n')
            self.assertFalse(self.checks._manifest_matches(self.tree, 'Cargo.toml', contract), extra)
        manifest.write_text(original.replace('path="tests/existing.rs"', 'path="tests/existing.rs"\ntest=false')
                            + '\n[[test]]\nname="new"\npath="tests/new.rs"\n')
        self.assertFalse(self.checks._manifest_matches(self.tree, 'Cargo.toml', contract))

    def test_environment_is_prepared_again_after_agent_adds_path_dependency(self):
        self.script('test -f ../dependency/ready || { echo "error: missing dependency"; exit 1; }')
        enabled = []
        calls = []
        def prepare():
            calls.append(True)
            if enabled:
                dependency = self.tree.parent / 'dependency'
                dependency.mkdir(exist_ok=True)
                (dependency / 'ready').write_text('ready')
        def repair(command, *args):
            enabled.append(True)
            return subprocess.CompletedProcess(command, 0)
        report = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
                    run_codex=repair, prepare_environment=prepare)
        self.assertTrue(report['ok'], report)
        self.assertEqual(len(calls), 2)

    def test_alignment_rejects_agent_edits_to_read_only_dependency_snapshot(self):
        import sys
        sys.path.insert(0, str(SCRIPT.parent))
        from rust_style_review_environment import DependencyRepairs
        repo = self.tree.parent / 'original/app'
        dependency = repo.parent / 'dependency'
        dependency.mkdir(parents=True)
        (dependency / 'Cargo.toml').write_text('[package]\nname="dep"\nversion="0.1.0"\nedition="2024"\n')
        (dependency / 'lib.rs').write_text('pub fn broken() {}\n')
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\ndep={path="../dependency"}\n')
        self.script('grep -q repaired ../dependency/lib.rs || { echo "error: broken dependency"; exit 1; }')
        manager = DependencyRepairs(repo, self.tree, self.tree.parent, read_only=True)
        manager.prepare()
        def repair(command, log, prompt, env):
            self.assertIn(str(self.tree.parent / 'dependency'), prompt)
            (self.tree.parent / 'dependency/lib.rs').write_text('pub fn repaired() {}\n')
            return subprocess.CompletedProcess(command, 0)
        report = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'], run_codex=repair,
                    dependency_repairs=manager, prepare_environment=manager.prepare)
        self.assertFalse(report['ok'], report)
        self.assertTrue(any(item['kind'] == 'dependency-scope' for item in report['unresolved']))
        self.assertEqual((dependency / 'lib.rs').read_text(), 'pub fn broken() {}\n')

    def test_real_parser_accepts_missing_dependencies_without_cargo(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = self.finalize()
        self.assertTrue(result['ok'], result)
        commands = [entry['command'] for entry in result['commands']]
        self.assertTrue(any('-Zunpretty=ast-tree' in command for command in commands))
        self.assertFalse(any('cargo' in command for command in commands))
        text = output.getvalue()
        self.assertIn('全项目 align-ci 开始；日志：', text)
        self.assertIn('全项目 align-ci 完成；日志：', text)
        self.assertIn('编译器纯语法检查 src/lib.rs 完成；日志：', text)
        for entry in result['commands']:
            self.assertIn(entry['log'], text)

    def test_alignment_agent_repairs_then_parser_checks_all_rust_changes(self):
        self.script('test -f src/other.rs || { echo "missing helper"; exit 1; }')
        calls = []
        def repair(command, log, prompt, env):
            calls.append(prompt)
            (self.tree / 'src/other.rs').write_text('pub fn helper() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(calls), 1)
        self.assertIn('src/other.rs', result['changed_paths'])
        parsed = [x['command'][-1] for x in result['commands'] if x['name'] == 'syntax']
        self.assertEqual(set(parsed), {'src/lib.rs', 'src/other.rs'})

    def test_repair_no_progress_is_persisted_across_resume(self):
        self.script('echo "error: persistent failure"; exit 1')
        calls = []
        def repair(command, *args):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)
        self.assertFalse(self.finalize(repair)['ok'])
        # Reloading the module represents a resumed scheduler process.
        spec = importlib.util.spec_from_file_location('resumed_checks', SCRIPT)
        self.checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.checks)
        resumed = self.finalize(repair)
        self.assertFalse(resumed['ok'])
        self.assertEqual(len(calls), 1)
        self.assertIn('no-progress', str(resumed['unresolved']))

    def test_changed_inputs_retry_without_resetting_persisted_budget(self):
        self.script('echo "error: persistent failure"; exit 1')
        calls = []
        def repair(command, *args):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)
        for index in range(18):
            (self.tree / 'src/lib.rs').write_text(f'pub const INPUT: usize = {index};\n')
            result = self.finalize(repair)
            self.assertFalse(result['ok'])
            self.assertEqual(len(calls), min(index + 1, 16))
        self.assertIn('diagnostic-batch-limit', str(result['unresolved']))

    def test_syntax_no_progress_is_persisted_across_calls(self):
        (self.tree / 'src/lib.rs').write_text('fn broken( {')
        calls = []
        def repair(command, *args):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)
        for _ in range(2):
            result = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
                run_codex=repair, alignment=False)
            self.assertFalse(result['ok'])
        self.assertEqual(len(calls), 1)

    def test_persisted_repair_state_rejects_malformed_or_symlink(self):
        self.script('echo "error: persistent failure"; exit 1')
        self.finalize(lambda command, *args: subprocess.CompletedProcess(command, 0))
        states = list((self.runtime / 'logs/final-style').glob('validation-repairs-*.json'))
        self.assertEqual(len(states), 1)
        state = states[0]
        state.write_text('{malformed')
        malformed = self.finalize()
        self.assertFalse(malformed['ok'])
        self.assertIn('repair-state', str(malformed['unresolved']))
        external = Path(self.temp.name) / 'external-state'
        external.write_text('untouched')
        state.unlink()
        state.symlink_to(external)
        linked = self.finalize()
        self.assertFalse(linked['ok'])
        self.assertIn('repair-state', str(linked['unresolved']))
        self.assertEqual(external.read_text(), 'untouched')

    def test_interrupted_repair_reserves_attempt_before_agent(self):
        self.script('echo "error: persistent failure"; exit 1')
        calls = []
        def interrupted(command, *args):
            calls.append(command)
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.finalize(interrupted)
        resumed = self.finalize()
        self.assertFalse(resumed['ok'])
        self.assertEqual(len(calls), 1)

    def test_external_recovery_rechecks_without_another_repair(self):
        marker = self.runtime / 'externally-ready'
        self.script(f'test -f "{marker}" || {{ echo "error: unavailable"; exit 1; }}')
        self.assertFalse(self.finalize(lambda command, *args:
            subprocess.CompletedProcess(command, 0))['ok'])
        marker.write_text('ready')
        recovered = self.finalize()
        self.assertTrue(recovered['ok'], recovered)
        self.assertTrue(any(item['name'] == 'alignment' for item in recovered['commands']))

    def test_repository_scope_uses_same_persistent_budget(self):
        self.script('echo "error: persistent failure"; exit 1')
        calls = []
        def repair(command, *args):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)
        for scope in (False, True, True):
            result = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
                run_codex=repair, repository_scope=scope)
            self.assertFalse(result['ok'])
        self.assertEqual(len(calls), 1)
        state = next((self.runtime / 'logs/final-style').glob('validation-repairs-*.json'))
        import json
        self.assertEqual(json.loads(state.read_text())['stages']['alignment']['attempts'], 1)

    def test_unsafe_runtime_directory_is_rejected_without_external_writes(self):
        external = Path(self.temp.name) / 'external-runtime'
        external.mkdir()
        self.runtime.symlink_to(external, target_is_directory=True)
        result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertIn('repair-state', str(result['unresolved']))
        self.assertEqual(list(external.iterdir()), [])

    def test_project_runtime_is_rejected_before_writing(self):
        self.runtime = self.tree / 'runtime'
        result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertFalse(self.runtime.exists())
        self.assertIn('repair-state', str(result['unresolved']))

    def test_alignment_stops_when_agent_has_no_changes(self):
        self.script('echo "same diagnostic"; exit 1')
        calls = []
        def repair(command, log, prompt, env):
            calls.append(prompt)
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertEqual(len(calls), 1)
        self.assertIn('progress', str(result['unresolved']))

    def test_agent_no_source_change_is_rechecked_before_declaring_no_progress(self):
        marker = self.runtime / 'service-ready'
        self.script(f'test -f "{marker}"')
        def repair(command, *args):
            marker.write_text('external condition recovered\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual([item['exit_code'] for item in result['commands'] if item['name'] == 'alignment'], [1, 0])

    def test_rejects_manifest_change(self):
        self.script('echo "needs repair"; exit 1')
        def repair(command, log, prompt, env):
            (self.tree / 'Cargo.toml').write_text('forbidden')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertIn('Cargo.toml', str(result['unresolved']))

    def test_actual_syntax_error_is_blocking_after_bounded_repairs(self):
        (self.tree / 'src/lib.rs').write_text('fn broken( {')
        result = self.finalize(lambda command, *args: subprocess.CompletedProcess(command, 0))
        self.assertFalse(result['ok'])
        failures = [x for x in result['commands'] if x['name'] == 'syntax' and x['exit_code']]
        self.assertTrue(failures)
        self.assertIn('unclosed delimiter', Path(failures[0]['log']).read_text())

    def test_no_installed_nightly_is_unverifiable_without_installing(self):
        with mock.patch.object(self.checks, '_installed_nightlies', return_value=[]):
            result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertIn('nightly', str(result['unresolved']))
        self.assertFalse(any('install' in x['command'] for x in result['commands']))

    def test_alignment_can_format_files_outside_initial_paths(self):
        self.script("printf 'pub fn extra() {}\\n' > src/extra.rs")
        result = self.finalize()
        self.assertTrue(result['ok'], result)
        self.assertIn('src/extra.rs', result['changed_paths'])

    def test_unchanged_diagnostic_stops_unproductive_source_rewrites(self):
        self.script('echo "same diagnostic"; exit 1')
        calls = []
        def repair(command, *args):
            calls.append(command)
            (self.tree / 'src/lib.rs').write_text(f'pub const VALUE: usize = {len(calls)};\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len([x for x in result['commands'] if x['name'] == 'alignment']), 2)
        self.assertIn('repeated-diagnostic', str(result['unresolved']))

    def test_new_diagnostic_batches_are_not_cut_off_after_three_repairs(self):
        self.script('count=$(sed -n "s@^// step=@@p" src/lib.rs)\n'
                    'test "$count" = 4 && exit 0\n'
                    'echo "error: diagnostic-batch-${count:-0}"\nexit 1')
        calls = []
        def repair(command, log, prompt, env):
            calls.append(prompt)
            self.assertIn('可以运行', prompt)
            (self.tree / 'src/lib.rs').write_text(f'// step={len(calls)}\npub fn value() {{}}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(calls), 4)

    def test_alignment_agent_can_fix_dependency_declarations_and_lockfiles(self):
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nexternal = "0.1"\n')
        self.script("grep -q 'external = \"0.2\"' Cargo.toml")
        def repair(command, log, prompt, env):
            manifest.write_text(manifest.read_text().replace('external = "0.1"', 'external = "0.2"'))
            (self.tree / 'Cargo.lock').write_text('updated dependency lock\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(set(result['dependency_paths']), {'Cargo.toml', 'Cargo.lock'})

    def test_dependency_permission_does_not_allow_package_changes_even_after_resume(self):
        self.script('echo package repair needed; exit 1')
        def repair(command, *args):
            manifest = self.tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text().replace('version="0.1.0"', 'version="0.2.0"'))
            return subprocess.CompletedProcess(command, 0)
        first = self.finalize(repair)
        self.assertFalse(first['ok'])
        second = self.finalize()
        self.assertFalse(second['ok'])
        self.assertEqual(second['commands'], [])
        self.assertIn('Cargo.toml', str(second['unresolved']))

    def test_dependency_fix_may_reformat_unchanged_package_fields(self):
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nexternal="0.1"\n')
        self.script('grep -q \'external = "0.2"\' Cargo.toml')
        def repair(command, *args):
            manifest.write_text(manifest.read_text().replace('="', ' = "').replace('external = "0.1"', 'external = "0.2"'))
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)

    def test_dependency_fix_is_recovered_if_process_stops_before_report(self):
        manifest = self.tree / 'Cargo.toml'
        manifest.write_text(manifest.read_text() + '[dependencies]\nexternal="0.1"\n')
        self.script('grep -q \'external="0.2"\' Cargo.toml')
        def interrupted(command, *args):
            manifest.write_text(manifest.read_text().replace('external="0.1"', 'external="0.2"'))
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.finalize(interrupted)
        resumed = self.finalize()
        self.assertTrue(resumed['ok'], resumed)
        self.assertIn('Cargo.toml', resumed['dependency_paths'])

    def test_each_alignment_batch_retains_its_own_lockfile_evidence(self):
        self.script('count=$(sed -n "s@^// step=@@p" src/lib.rs)\n'
                    'echo "lock-${count:-0}" > Cargo.lock\n'
                    'test "$count" = 2 && exit 0\n'
                    'echo "error: batch-${count:-0}"\nexit 1')
        calls = []
        def repair(command, *args):
            calls.append(command)
            (self.tree / 'src/lib.rs').write_text(f'// step={len(calls)}\npub fn value() {{}}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        artifacts = [Path(item['artifact']) for item in result['side_effects']]
        self.assertEqual(len(set(artifacts)), 3)
        self.assertEqual([path.read_text().strip() for path in artifacts], ['lock-0', 'lock-1', 'lock-2'])

    def test_syntax_repair_still_cannot_change_dependency_declarations(self):
        (self.tree / 'src/lib.rs').write_text('fn bad( {')
        def repair(command, *args):
            manifest = self.tree / 'Cargo.toml'
            manifest.write_text(manifest.read_text() + '[dependencies]\nexternal="0.2"\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertIn('Cargo.toml', str(result['unresolved']))

    def test_workspace_edition_is_resolved_without_cargo(self):
        (self.tree / 'Cargo.toml').write_text('[workspace]\nmembers=["member"]\n[workspace.package]\nedition="2021"\n')
        (self.tree / 'member').mkdir()
        (self.tree / 'member/Cargo.toml').write_text('[package]\nname="member"\nversion="0.1.0"\nedition.workspace=true\n')
        (self.tree / 'member/lib.rs').write_text('pub async fn f() {}\n')
        result = self.finalize(paths=['member/lib.rs'])
        self.assertTrue(result['ok'], result)
        command = next(x['command'] for x in result['commands'] if x['name'] == 'syntax')
        self.assertEqual(command[command.index('--edition') + 1], '2021')

    def test_configured_missing_nightly_is_reported_without_install(self):
        (self.tree / '.infra/tools').mkdir()
        (self.tree / '.infra/tools/defaults.toml').write_text('nightly_toolchain="nightly-1900-01-01"\n')
        result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertIn('nightly-1900-01-01', str(result['unresolved']))
        self.assertFalse(any(x['name'] == 'syntax' for x in result['commands']))

    def test_syntax_repair_is_parsed_again(self):
        (self.tree / 'src/lib.rs').write_text('fn bad( {')
        def repair(command, log, prompt, env):
            self.assertNotIn('RUSTC_BOOTSTRAP', env)
            (self.tree / 'src/lib.rs').write_text('pub fn good() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len([x for x in result['commands'] if x['name'] == 'syntax']), 2)

    def test_agent_cannot_change_codex_review_rules(self):
        rules = self.tree / '.codex/rust-style-rules'
        rules.mkdir(parents=True)
        rule = rules / 'rust-coding.mdc'
        rule.write_text('original rule')
        self.script('echo "style repair needed"; exit 1')
        def repair(command, *args):
            rule.write_text('weakened rule')
            (self.tree / 'src/lib.rs').write_text('pub fn changed() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'])
        self.assertIn('.codex/rust-style-rules/rust-coding.mdc', str(result['unresolved']))

    def test_multiline_dependency_inline_table_does_not_block_edition(self):
        manifest = self.tree / 'Cargo.toml'
        text = ('[package]\nname="fixture"\nversion="0.1.0"\nedition="2024"\n'
                '[dependencies]\nredaction-runtime = {\n'
                '  package="redaction", path="../../../", features=["derive"],\n}\n')
        manifest.write_text(text)
        result = self.finalize()
        self.assertTrue(result['ok'], result)
        self.assertEqual(manifest.read_text(), text)
        command = next(x['command'] for x in result['commands'] if x['name'] == 'syntax')
        self.assertEqual(command[command.index('--edition') + 1], '2024')

    def test_multiline_dependency_inline_table_with_workspace_edition(self):
        (self.tree / 'Cargo.toml').write_text(
            '[workspace]\nmembers=["member"]\n[workspace.package]\nedition="2021"\n'
            '[workspace.dependencies]\nredaction-runtime = {\n package="redaction", path="../",\n}\n')
        (self.tree / 'member').mkdir()
        (self.tree / 'member/Cargo.toml').write_text(
            '[package]\nname="member"\nversion="0.1.0"\nedition.workspace=true\n'
            '[dependencies]\nredaction-runtime = {\n workspace=true,\n}\n')
        (self.tree / 'member/lib.rs').write_text('pub async fn f() {}\n')
        result = self.finalize(paths=['member/lib.rs'])
        self.assertTrue(result['ok'], result)
        command = next(x['command'] for x in result['commands'] if x['name'] == 'syntax')
        self.assertEqual(command[command.index('--edition') + 1], '2021')

    def test_each_finalization_retains_previous_attempt_logs(self):
        first = self.finalize()
        original = {Path(item['log']): Path(item['log']).read_bytes()
                    for item in first['commands']}
        second = self.finalize()
        self.assertTrue(second['ok'], second)
        self.assertNotEqual(first['logs'], second['logs'])
        for path, content in original.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertTrue((Path(first['logs']) / 'result.json').is_file())
        self.assertTrue((Path(second['logs']) / 'result.json').is_file())

    def test_pure_syntax_acceptance_does_not_align_or_repair(self):
        self.script('echo alignment must not execute; exit 1')
        result = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
            run_codex=self.no_repair, alignment=False, allow_repair=False)
        self.assertTrue(result['ok'], result)
        self.assertTrue(all(item['name'] == 'syntax' for item in result['commands']))
        (self.tree / 'src/lib.rs').write_text('fn broken( {')
        failed = self.checks.finalize_style(self.tree, self.runtime, ['src/lib.rs'],
            run_codex=self.no_repair, alignment=False, allow_repair=False)
        self.assertFalse(failed['ok'])
        self.assertEqual(len(failed['commands']), 1)
        self.assertEqual(failed['commands'][0]['name'], 'syntax')
        self.assertEqual(failed['unresolved'][0]['kind'], 'syntax')

    def test_git_index_change_is_rejected(self):
        # A hand-built Git metadata fixture avoids altering any real repository.
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        index = self.tree / '.git/index'
        index.write_bytes(b'original-index')
        self.script('printf changed-index > .git/index')
        result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertIn('HEAD/index', str(result['unresolved']))

    def test_alignment_generated_lock_is_retained_for_following_repairs(self):
        lock = self.tree / 'Cargo.lock'
        lock.write_text('original isolated lock\n')
        self.script('echo generated > Cargo.lock; grep -q repaired src/lib.rs')
        calls = []
        def repair(command, *args):
            calls.append(command)
            self.assertEqual(lock.read_text(), 'generated\n')
            (self.tree / 'src/lib.rs').write_text('// repaired\npub fn value() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(calls), 1)
        self.assertEqual(lock.read_text(), 'generated\n')
        self.assertIn('Cargo.lock', result['dependency_paths'])
        self.assertTrue(result['side_effects'])

    def test_post_style_clippy_failure_calls_agent_and_retries_entire_alignment(self):
        self.script("grep -q repaired src/lib.rs && exit 0\n"
                    "echo '✅ Rust style operation completed successfully.'\n"
                    "echo 'error[E0308]: mismatched types'\n"
                    "echo '❌ rs-infra-ci: check failed: cargo [\"+nightly\", \"clippy\", \"--workspace\"] failed with exit status: 101'\n"
                    'exit 1')
        calls = []
        def repair(command, log, prompt, env):
            calls.append(prompt)
            self.assertIn('Clippy', prompt)
            (self.tree / 'src/lib.rs').write_text('// repaired\npub fn value() {}\n')
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['commands'][0]['exit_code'], 1)
        self.assertEqual(len(calls), 1)
        alignment = [item for item in result['commands'] if item['name'] == 'alignment']
        self.assertEqual([item['exit_code'] for item in alignment], [1, 0])
        self.assertTrue(any(item['name'] == 'syntax' for item in result['commands']))

    def test_unresolved_clippy_failure_cannot_enter_syntax_or_writeback(self):
        self.script("echo '✅ Rust style operation completed successfully.'\n"
                    "echo '❌ rs-infra-ci: check failed: cargo [\"clippy\"] failed with exit status: 101'\n"
                    'exit 1')
        calls = []
        def repair(command, *args):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)
        result = self.finalize(repair)
        self.assertFalse(result['ok'], result)
        self.assertEqual(len(calls), 1)
        self.assertFalse(any(item['name'] == 'syntax' for item in result['commands']))

    def test_unknown_failure_after_style_success_is_not_ignored(self):
        self.script("echo '✅ Rust style operation completed successfully.'\necho unknown failure\nexit 1")
        result = self.finalize(lambda command, *args: subprocess.CompletedProcess(command, 0))
        self.assertFalse(result['ok'])
        self.assertEqual(result.get('warnings', []), [])

    def test_git_stat_cache_refresh_is_not_a_staged_change(self):
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        subprocess.run(['git', '-C', str(self.tree), 'add', 'Cargo.toml', 'src/lib.rs'], check=True)
        self.script('git update-index --refresh >/dev/null; git update-index --index-version 4')
        # Preserve blobs and modes while changing the index stat cache.
        source = self.tree / 'src/lib.rs'
        source.write_bytes(source.read_bytes())
        result = self.finalize()
        self.assertTrue(result['ok'], result)

    def test_agent_cannot_change_index_flags(self):
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        subprocess.run(['git', '-C', str(self.tree), 'add', 'src/lib.rs'], check=True)
        self.script('git update-index --skip-worktree src/lib.rs')
        result = self.finalize()
        self.assertFalse(result['ok'])
        self.assertIn('HEAD/index', str(result['unresolved']))

    def test_alignment_and_repair_agent_trust_existing_path_dependencies(self):
        self.script(
            'test "$RS_INFRA_TRUST_EXISTING_PATH_DEPENDENCIES" = "1" || { echo missing-env; exit 1; }\n'
            'grep -q repaired src/lib.rs && exit 0\n'
            'echo clippy-fail\n'
            'exit 1\n'
        )
        seen_envs = []

        def repair(command, log, prompt, env):
            seen_envs.append(env.get('RS_INFRA_TRUST_EXISTING_PATH_DEPENDENCIES'))
            (self.tree / 'src/lib.rs').write_text('// repaired\npub fn value() {}\n')
            return subprocess.CompletedProcess(command, 0)

        result = self.finalize(repair)
        self.assertTrue(result['ok'], result)
        self.assertEqual(seen_envs, ['1'])


if __name__ == '__main__':
    unittest.main()

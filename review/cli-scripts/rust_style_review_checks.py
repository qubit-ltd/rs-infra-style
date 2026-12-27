"""Run one integrated alignment phase followed by dependency-free Rust parsing."""

from __future__ import annotations

import hashlib
import difflib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import tomllib
from rust_style_review_state import is_paired_diagnostic, _mask_comments_and_literals


_EXCLUDED = {'.git', 'target', 'node_modules', '__pycache__'}


def _canonical_contract(value):
    if not isinstance(value, list):
        return value
    try:
        return json.dumps(tomllib.loads('\n'.join(value)), sort_keys=True, default=str)
    except tomllib.TOMLDecodeError:
        # Preserve conservative checks for newer TOML syntax Python cannot parse.
        return value


def _manifest_contract(text):
    """Keep non-dependency tables immutable, including package and feature contracts."""
    protected = []
    dependency = False
    for line in text.splitlines():
        header = re.fullmatch(r'\s*\[([^\[\]]+)\]\s*(?:#.*)?', line)
        if header:
            dependency = bool(re.match(
                r'^(?:(?:workspace\.)?(?:dependencies|dev-dependencies|build-dependencies)(?:\.|$)'
                r'|target\..*\.(?:dependencies|dev-dependencies|build-dependencies)(?:\.|$)'
                r'|(?:patch|replace)(?:\.|$))', header[1].strip()))
        elif line.lstrip().startswith('[['):
            dependency = False
        if not dependency and line.strip() and not line.lstrip().startswith('#'):
            protected.append(line.strip())
    return _canonical_contract(protected)


def _manifest_matches(tree, path, contract):
    """Preserve target identities/options; permit safe Rust target registration.

    Compare against the original persisted contract, including older sessions;
    never rebaseline an agent's rejected changes on resume.
    """
    target = tree / path
    if not target.is_file() or target.is_symlink():
        return False
    current = _manifest_contract(target.read_text())
    if current == contract:
        return True
    try:
        before, after = json.loads(contract), json.loads(current)
    except (TypeError, ValueError):
        return False
    def valid_entry(value, directory=None):
        if not isinstance(value, str):
            return False
        relative = Path(value)
        entry = target.parent / relative
        return (not relative.is_absolute() and '..' not in relative.parts
                and relative.suffix == '.rs' and entry.is_file() and not entry.is_symlink()
                and (directory is None or relative.parts[0] == directory)
                and not any(parent.is_symlink() for parent in entry.parents
                            if parent != tree and tree in parent.parents))

    def same_target(old, new):
        new = dict(new)
        if old.get('path') != new.get('path'):
            if not valid_entry(new.get('path')):
                return False
            if 'path' in old:
                new['path'] = old['path']
            else:
                new.pop('path', None)
        return old == new

    for kind in ('lib', 'bin', 'test', 'bench', 'example'):
        old_targets, new_targets = before.get(kind, []), after.get(kind, [])
        if old_targets == new_targets:
            continue
        if kind == 'lib':
            if not (isinstance(old_targets, dict) and isinstance(new_targets, dict)
                    and same_target(old_targets, new_targets)):
                return False
        else:
            if not isinstance(old_targets, list) or not isinstance(new_targets, list):
                return False
            if any(not isinstance(item, dict) or not isinstance(item.get('name'), str)
                   or not item['name'] for item in old_targets + new_targets):
                return False
            old_by_name = {item['name']: item for item in old_targets}
            new_by_name = {item['name']: item for item in new_targets}
            if (len(old_by_name) != len(old_targets) or len(new_by_name) != len(new_targets)
                    or not old_by_name.keys() <= new_by_name.keys()):
                return False
            for name, old in old_by_name.items():
                if not same_target(old, new_by_name[name]):
                    return False
            for name in new_by_name.keys() - old_by_name.keys():
                new = new_by_name[name]
                directory = {'test': 'tests', 'bench': 'benches', 'example': 'examples'}.get(kind)
                if (directory is None or not valid_entry(new.get('path'), directory)
                        or set(new) - {'name', 'path', 'required-features', 'harness'}):
                    return False
                if 'harness' in new and (not isinstance(new['harness'], bool)
                                         or (kind != 'bench' and not new['harness'])):
                    return False
                features = new.get('required-features', [])
                if not isinstance(features, list) or any(not isinstance(item, str) or not item for item in features):
                    return False
        # Cargo target order is immaterial. Strip only the registrations and
        # relocations checked above; every other package/feature option survives
        # the final protected-contract comparison unchanged.
        if kind in before:
            after[kind] = before[kind]
        else:
            after.pop(kind, None)
    return before == after


def _failure_signature(log, tree):
    text = re.sub(r'\x1b\[[0-9;]*m', '', Path(log).read_text(errors='replace'))
    lines = text.replace(str(tree), '<tree>').splitlines()
    diagnostics = [line.strip() for line in lines
                   if re.match(r'\s*(?:error(?:\[|:)|--> |::: )', line)]
    # Cargo's custom-build wrapper is identical for unrelated native failures.
    # Include CMake's indented explanation, including wrapped message lines.
    diagnostics.extend(re.sub(r'\s+', ' ', match.group()).strip() for match in re.finditer(
        r'(?m)^[ \t]*CMake Error[^\n]*(?:\n[ \t]+[^\n]*)+', '\n'.join(lines)))
    # Keep repeated diagnostics and source locations; normalize concurrent output order.
    return hashlib.sha256('\n'.join(sorted(diagnostics) if diagnostics else lines).encode()).hexdigest()


def _alignment_environment_failure(record):
    """Recognize infrastructure and native input failures outside Rust source."""
    text = Path(record['log']).read_text(errors='replace')
    if re.search(r'rs-infra-tools: failed: main branch returned no revision', text):
        return {'kind': 'environment', 'reason': 'infra-revision-resolution',
                'logs': [record['log']], 'cwd': record['cwd'],
                'action': '检查 rs-infra 工具仓库的 main 分支及网络访问，然后恢复运行；'
                          '已完成的审查及集成改动保留。'}
    diagnostic = re.search(r'SDK_INPUT_REJECTED:\s*fixed prepared\s+manifest missing', text)
    if diagnostic is None:
        return None
    missing = []
    for value in re.findall(r'(?m)^\s*cargo:rerun-if-changed=(.+)$', text):
        path = Path(value.strip())
        if path.name != 'forgecad-sdk-prepared.json':
            continue
        if not path.is_absolute():
            path = Path(record['cwd']) / path
        if not path.is_file():
            missing.append(str(path))
    return {'kind': 'environment', 'reason': 'missing-native-sdk-input',
            'diagnostic': re.sub(r'\s+', ' ', diagnostic.group()),
            'missing_paths': sorted(set(missing)), 'logs': [record['log']],
            'cwd': record['cwd'],
            'action': '提供真实且准备完整的 SDK 或项目真实构建的 runtime，并在恢复进程中配置；'
                      '不得伪造 SDK 清单或用 libc 等无关库替代。已完成的审查及集成改动保留。'}


def _snapshot(tree: Path, runtime: Path) -> dict:
    state = {}
    for directory, children, files in os.walk(tree, followlinks=False):
        files = [*files, *(name for name in children if (Path(directory) / name).is_symlink())]
        children[:] = [name for name in children if name not in _EXCLUDED
                       and (Path(directory) / name).resolve() != runtime
                       and not (Path(directory) / name).is_symlink()]
        for name in files:
            path = Path(directory) / name
            relative = path.relative_to(tree).as_posix()
            info = path.lstat()
            digest = (os.readlink(path) if path.is_symlink()
                      else hashlib.sha256(path.read_bytes()).hexdigest())
            state[relative] = (stat.S_IMODE(info.st_mode), digest)
    return state


def _git_state(tree: Path) -> dict:
    state = {}
    for name in ('HEAD', 'index'):
        result = subprocess.run(['git', '-C', str(tree), 'rev-parse', '--git-path', name],
                                capture_output=True, text=True)
        if result.returncode:
            continue
        path = Path(result.stdout.strip())
        if not path.is_absolute():
            path = tree / path
        if name == 'index':
            semantic = subprocess.run(['git', '-C', str(tree), 'ls-files', '--stage', '-v', '-z'],
                                      capture_output=True)
            staged = subprocess.run(['git', '-C', str(tree), 'diff', '--cached', '--raw', '--no-abbrev'],
                                    capture_output=True)
            state[name] = (semantic.returncode, semantic.stdout) if not semantic.returncode else (
                semantic.returncode, path.read_bytes() if path.is_file() else None)
            state['staged'] = (staged.returncode, staged.stdout)
        else:
            state[name] = path.read_bytes() if path.is_file() else None
    head = subprocess.run(['git', '-C', str(tree), 'rev-parse', 'HEAD'], capture_output=True)
    state['resolved_HEAD'] = head.stdout if not head.returncode else None
    return state


def _installed_nightlies(tree: Path, env: dict) -> list[str]:
    try:
        result = subprocess.run(['rustup', 'toolchain', 'list'], cwd=tree, env=env,
                                capture_output=True, text=True)
    except OSError:
        return []
    if result.returncode:
        return []
    return [line.split()[0] for line in result.stdout.splitlines()
            if line.startswith('nightly')]


def _manifest_editions(path: Path) -> dict:
    text = path.read_text()
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        # Cargo accepts newer TOML syntax in dependency tables than Python 3.12.
        # Parse only the edition-owning tables; never rewrite the manifest or
        # ask Cargo to resolve dependencies just to determine a parser edition.
        sections = []
        selected = False
        for line in text.splitlines(keepends=True):
            header = re.fullmatch(r'\s*\[([^\[\]]+)\]\s*(?:#.*)?', line.strip())
            if header:
                selected = header.group(1).strip() in {'package', 'workspace.package'}
                if selected:
                    sections.append(line)
            elif re.match(r'\s*\[\[', line):
                selected = False
            elif selected:
                sections.append(line)
        if not sections:
            raise ValueError(f'无法提取 manifest edition 配置：{path}')
        return tomllib.loads(''.join(sections))


def _manifest_config(tree: Path, relative: str) -> tuple[str, str | None]:
    directory = (tree / relative).parent
    parents = []
    while directory == tree or tree in directory.parents:
        parents.append(directory)
        if directory == tree:
            break
        directory = directory.parent
    manifests = [(parent, _manifest_editions(parent / 'Cargo.toml'))
                 for parent in parents if (parent / 'Cargo.toml').is_file()]
    if not manifests:
        raise ValueError(f'找不到 Cargo.toml：{relative}')
    edition = manifests[0][1].get('package', {}).get('edition', '2015')
    if isinstance(edition, dict):
        edition = next((data.get('workspace', {}).get('package', {}).get('edition')
                        for _, data in manifests
                        if data.get('workspace', {}).get('package', {}).get('edition')), None)
    if str(edition) not in {'2015', '2018', '2021', '2024'}:
        raise ValueError(f'无法解析 Rust edition：{relative}')
    channel = None
    for parent in parents:
        defaults = parent / '.infra/tools/defaults.toml'
        if defaults.is_file():
            channel = tomllib.loads(defaults.read_text()).get('nightly_toolchain')
            if channel:
                break
        toolchain = parent / 'rust-toolchain.toml'
        plain = parent / 'rust-toolchain'
        candidate = (tomllib.loads(toolchain.read_text()).get('toolchain', {}).get('channel')
                     if toolchain.is_file() else plain.read_text().strip() if plain.is_file() else None)
        if candidate and candidate.startswith('nightly'):
            channel = candidate
            break
    return str(edition), channel


def _alignment_roots(tree, paths):
    def has_entry(directory):
        entry = directory / '.infra/bin/align-ci.sh'
        if not entry.is_file():
            return False
        if entry.is_symlink() or any(parent.is_symlink() for parent in entry.parents
                                     if parent != tree and tree in parent.parents):
            raise ValueError(f'alignment 入口不能是符号链接：{entry}')
        return True
    if has_entry(tree):
        return [tree]
    roots = set()
    for relative in sorted(paths):
        if not relative.endswith('.rs'):
            continue
        parents = []
        directory = (tree / relative).parent
        while directory != tree and tree in directory.parents:
            parents.append(directory)
            directory = directory.parent
        owner = next((parent for parent in reversed(parents)
                      if (parent / 'Cargo.toml').is_file() and has_entry(parent)), None)
        if owner is None:
            raise ValueError(f'找不到源码所属项目的 .infra/bin/align-ci.sh：{relative}')
        roots.add(owner)
    if not roots:
        raise ValueError(f'找不到 alignment 入口：{tree}')
    return sorted(roots)


def _module_entry_signature(path, text):
    """Describe pure module registrations, preserving gates and child locations."""
    code = _mask_comments_and_literals(text)
    pattern = re.compile(r'(?P<attrs>(?:#\s*\[[^\]]*\]\s*)*)'
                         r'(?P<visibility>pub(?:\s*\([^)]*\))?\s+)?'
                         r'mod\s+(?P<name>(?:r#)?[A-Za-z_]\w*)\s*;')
    matches = list(pattern.finditer(code))
    if not matches or pattern.sub('', code).strip():
        return None
    item = Path(path)
    root = item.parent if item.name in ('mod.rs', 'lib.rs', 'main.rs') else item.with_suffix('')
    entries = []
    for match in matches:
        attributes, child = [], root / match['name'].removeprefix('r#')
        for attribute in re.finditer(r'#\s*\[[^\]]*\]', code[match.start('attrs'):match.end('attrs')]):
            start = match.start('attrs') + attribute.start()
            raw = text[start:match.start('attrs') + attribute.end()]
            explicit = re.fullmatch(r'#\s*\[\s*path\s*=\s*"([^"\\]*)"\s*\]', raw)
            if explicit:
                target = item.parent / explicit[1]
                child = target.parent if target.name == 'mod.rs' else target.with_suffix('')
            else:
                # Keep string contents intact, including cfg feature names.
                attributes.append(tuple(re.findall(r'"(?:\\.|[^"\\])*"|\w+|[^\s]', raw)))
        entries.append((re.sub(r'\s+', '', match['visibility'] or ''), match['name'],
                        tuple(attributes), os.path.normpath(child)))
    return tuple(entries)


def _rust_file_moves(tree, before, after, versions):
    """Recognize owner renames and equivalent module entries, never bare removals."""
    removed = sorted(path for path in before.keys() - after.keys()
                     if path.endswith('.rs') and not path.startswith('.codex/'))
    added = {path for path in after.keys() - before.keys()
             if path.endswith('.rs') and not path.startswith('.codex/')}
    moves = {}

    def declarations(text):
        return set(re.findall(r'\b(?:struct|enum|trait|type|fn)\s+(?:r#)?([A-Za-z_]\w*)',
                              _mask_comments_and_literals(text)))

    def public_uses(text):
        code = _mask_comments_and_literals(text)
        return tuple(sorted(re.sub(r'\s+', '', match)
                            for match in re.findall(
                                r'(?m)^\s*pub(?:\([^)]*\))?\s+use\s+([^;]+);', code)))

    def public_use_names(text):
        code = _mask_comments_and_literals(text)
        names = set()
        for statement in re.findall(
                r'(?m)^\s*pub(?:\([^)]*\))?\s+use\s+([^;]+);', code):
            leaf = statement.rsplit('::', 1)[-1].strip().strip('{}')
            for part in leaf.split(','):
                part = part.strip()
                if not part or part == '*':
                    continue
                names.add(re.split(r'\s+as\s+', part)[-1].strip())
        return names

    def modules(text):
        return set(re.findall(
            r'(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;',
            _mask_comments_and_literals(text)))

    for old in removed:
        original = versions.get(before[old][1])
        signature = _module_entry_signature(old, original) if original is not None else None
        # A test may move between the internal and integration-test trees.
        # Exact bytes in one retained destination prove preservation even if
        # that destination already existed; never treat bare deletion as a move.
        if original is not None and re.search(r'\bfn\s+test_\w+', _mask_comments_and_literals(original)):
            retained = [p for p in after if p.endswith('.rs') and not p.startswith('.codex/')
                        and before[old][1] == after[p][1] and not (tree / p).is_symlink()]
            if len(retained) == 1:
                moves[old] = retained[0]
                added.discard(retained[0])
                continue
        item = Path(old)
        if item.name == 'main.rs':
            # Consolidate a pure Cargo module entry into its sibling module
            # tree while preserving every existing declaration. Added modules
            # may be the tests that triggered the alignment repair.
            counterpart = (item.parent / 'mod.rs').as_posix()
            counterpart_signature = (_module_entry_signature(
                counterpart, versions.get(after[counterpart][1], ''))
                if counterpart in after and not (tree / counterpart).is_symlink() else None)
            if (signature is not None and counterpart_signature is not None
                    and set(signature).issubset(counterpart_signature)):
                moves[old] = counterpart
                continue
        counterpart = (item.parent.with_suffix('.rs') if item.name == 'mod.rs'
                       else item.with_suffix('') / 'mod.rs').as_posix()
        if (signature is not None and counterpart in after and not (tree / counterpart).is_symlink()
                and (counterpart not in before or signature == _module_entry_signature(
                    counterpart, versions.get(before[counterpart][1], '')))
                and signature == _module_entry_signature(counterpart, versions.get(after[counterpart][1], ''))):
            # foo.rs and foo/mod.rs have the same child namespace. Only pure,
            # equivalent registrations may consolidate into an existing entry.
            moves[old] = counterpart
            added.discard(counterpart)
            continue
        matches = []
        for new in sorted(added):
            if Path(old).parent != Path(new).parent or (tree / new).is_symlink():
                continue
            if before[old][1] == after[new][1]:
                matches.append(new)
                continue
            current = versions.get(after[new][1])
            if original is None or current is None:
                continue
            if signature is not None and signature == _module_entry_signature(new, current):
                matches.append(new)
                continue
            names = declarations(original)
            uses = public_uses(original)
            if ((names and names == declarations(current))
                    or (uses and uses == public_uses(current))):
                if (difflib.SequenceMatcher(None, original, current, autojunk=False).ratio() >= 0.9):
                    matches.append(new)

        if len(matches) == 1:
            moves[old] = matches[0]
            added.remove(matches[0])
            continue

        nested_counterpart = (item.with_suffix('') / item.name).as_posix()
        nested_matches = (nested_counterpart in after and
                          not (tree / nested_counterpart).is_symlink() and
                          before[old][1] == after[nested_counterpart][1])
        if (not nested_matches and nested_counterpart in after
                and not (tree / nested_counterpart).is_symlink()):
            current = versions.get(after[nested_counterpart][1])
            if original is not None and current is not None:
                names = declarations(original)
                uses = public_uses(original)
                nested_matches = bool(
                    ((names and names == declarations(current))
                     or (uses and uses == public_uses(current)))
                    and difflib.SequenceMatcher(
                        None, original, current, autojunk=False).ratio() >= 0.9)
        if nested_matches:
            # A same-named module directory can already contain an identical
            # implementation. Accept removing the owner file when alignment
            # routes it through that source, including formatting-only edits.
            moves[old] = nested_counterpart
            continue

        owner_kind = ('trait' if item.stem.endswith('_trait') else
                      'type' if item.stem.endswith('_type') else None)
        if owner_kind and original is not None:
            def snake_case(name):
                name = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1_\2', name)
                return re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', name).lower()

            declarations_pattern = (r'\btrait\s+(?:r#)?([A-Za-z_]\w*)' if owner_kind == 'trait'
                                    else r'\b(?:struct|enum|type)\s+(?:r#)?([A-Za-z_]\w*)')
            owner_names = re.findall(declarations_pattern, _mask_comments_and_literals(original))
            for owner_name in owner_names:
                target = (item.parent / f'{snake_case(owner_name)}.rs').as_posix()
                if target not in after or (tree / target).is_symlink():
                    continue
                current = versions.get(after[target][1])
                if current is None or owner_name not in re.findall(
                        declarations_pattern, _mask_comments_and_literals(current)):
                    continue
                if target in before and before[target][1] != after[target][1]:
                    displaced_digest = before[target][1]
                    displaced = versions.get(displaced_digest)
                    previous_modules = modules(displaced) if displaced is not None else set()
                    previous_uses = public_use_names(displaced) if displaced is not None else set()
                    previous_declarations = declarations(displaced) if displaced is not None else set()
                    previous_modules.discard(item.stem)
                    preserved = False
                    for path in after:
                        if path == target or not path.endswith('.rs') or (tree / path).is_symlink():
                            continue
                        current_displaced = versions.get(after[path][1])
                        if current_displaced is None:
                            continue
                        if after[path][1] == displaced_digest:
                            preserved = True
                            break
                        current_modules = modules(current_displaced)
                        retargeted_owner = (snake_case(owner_name) in current_modules
                                            and item.stem in modules(displaced or ''))
                        if (retargeted_owner
                                and previous_modules.issubset(current_modules)
                                and previous_uses.issubset(public_use_names(current_displaced))
                                and previous_declarations.issubset(
                                    declarations(current_displaced))):
                            preserved = True
                            break
                    if not preserved:
                        continue
                moves[old] = target
                break

    # A same-named child module can be promoted into its parent owner file.
    # Accept that consolidation only when every source declaration survives,
    # and the parent's previous exports and sibling modules remain available.
    for old in removed:
        if old in moves:
            continue
        item = Path(old)
        if item.parent.name != item.stem:
            continue
        target = item.parent.with_suffix('.rs').as_posix()
        if target not in after or (tree / target).is_symlink():
            continue
        original, current = versions.get(before[old][1]), versions.get(after[target][1])
        if original is None or current is None:
            continue
        source_names = declarations(original)
        if not source_names or not source_names.issubset(declarations(current)):
            continue
        if target in before:
            previous_parent = versions.get(before[target][1])
            if previous_parent is not None:
                preserved_names = declarations(current) | public_use_names(current)
                if not public_use_names(previous_parent).issubset(preserved_names):
                    continue
                previous_modules = modules(previous_parent) - {item.stem}
                if not previous_modules.issubset(modules(current)):
                    continue
        moves[old] = target

    # When an owner file and its module directory move together, descendants
    # may cross directories while retaining the same relative path. Recognize
    # only such paired subtree moves, and require identical or strongly
    # equivalent descendant contents before treating a removal as a rename.
    module_roots = [(Path(old).with_suffix('').as_posix() + '/',
                     Path(new).with_suffix('').as_posix() + '/')
                    for old, new in moves.items()
                    if Path(old).suffix == '.rs' and Path(new).suffix == '.rs'
                    and Path(old).parent == Path(new).parent]
    for old in removed:
        if old in moves:
            continue
        for old_root, new_root in module_roots:
            if not old.startswith(old_root):
                continue
            target = new_root + old[len(old_root):]
            if target not in after or (tree / target).is_symlink():
                continue
            original, current = versions.get(before[old][1]), versions.get(after[target][1])
            if original is None or current is None:
                continue
            equivalent = before[old][1] == after[target][1]
            if not equivalent:
                names = declarations(original)
                equivalent = (names and names == declarations(current)
                              and difflib.SequenceMatcher(
                                  None, original, current, autojunk=False).ratio() >= 0.9)
            if equivalent:
                moves[old] = target
                added.discard(target)
                break
    return moves


def _repair_state_directory(runtime, tree):
    runtime = Path(os.path.abspath(runtime))
    for path in (runtime, *runtime.parents):
        if path.is_symlink():
            raise ValueError(f'repair-state runtime cannot contain symlinks: {path}')
    if runtime == tree or tree in runtime.parents:
        raise ValueError('repair-state runtime must be outside the project')
    directory = runtime / 'logs' / 'final-style'
    for path in (runtime / 'logs', directory):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f'repair-state directory is unsafe: {path}')
    directory.mkdir(parents=True, exist_ok=True)
    return runtime, directory


def _read_repair_state(path, identity):
    if path.is_symlink():
        raise ValueError('repair-state cannot be a symlink')
    if not path.exists():
        return {'version': 1, 'tree': identity, 'stages': {
            stage: {'attempts': 0, 'inputs': []} for stage in ('alignment', 'syntax')}}
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError('repair-state must be a regular file')
        state = json.load(source)
    if (not isinstance(state, dict) or state.get('version') != 1
            or state.get('tree') != identity or not isinstance(state.get('stages'), dict)
            or set(state['stages']) != {'alignment', 'syntax'}):
        raise ValueError('repair-state identity or schema is invalid')
    for value in state['stages'].values():
        if (not isinstance(value, dict) or type(value.get('attempts')) is not int
                or not 0 <= value['attempts'] <= 16 or not isinstance(value.get('inputs'), list)
                or len(value['inputs']) > 32
                or any(not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{64}', key)
                       for key in value['inputs'])
                or not value['attempts'] <= len(value['inputs']) <= 2 * value['attempts']
                or len(set(value['inputs'])) != len(value['inputs'])):
            raise ValueError('repair-state budget or evidence is invalid')
    return state


def _write_repair_state(path, state):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('repair-state target is unsafe')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent,
                                         prefix='.repair-state-', delete=False) as output:
            temporary = Path(output.name)
            json.dump(state, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def finalize_style(tree, runtime, paths, *, run_codex, model=None, env=None,
                   alignment=True, allow_repair=True, prepare_environment=None, dependency_repairs=None,
                   repository_scope=False) -> dict:
    """Verify full alignment, then parse Rust without dependency resolution."""
    tree = Path(tree).resolve()
    try:
        runtime, log_root = _repair_state_directory(runtime, tree)
    except (OSError, ValueError) as error:
        return {'ok': False, 'changed_paths': [], 'commands': [], 'unresolved': [
            {'kind': 'repair-state', 'reason': str(error)}], 'logs': None,
            'side_effects': [], 'warnings': [], 'dependency_paths': [], 'relocations': {}}
    number = 1
    while True:
        logs = log_root / f'attempt-{number}'
        try:
            logs.mkdir()
            break
        except FileExistsError:
            number += 1
    process_env = dict(os.environ if env is None else env)
    process_env.pop('RUSTC_BOOTSTRAP', None)
    process_env['RUSTUP_AUTO_INSTALL'] = '0'
    process_env['RS_INFRA_TRUST_EXISTING_PATH_DEPENDENCIES'] = '1'
    rust_versions = {}
    def snapshot():
        state = _snapshot(tree, runtime)
        for path, (_, digest) in state.items():
            if path.endswith('.rs') and not path.startswith('.codex/') and digest not in rust_versions:
                source = tree / path
                if source.is_file() and not source.is_symlink():
                    rust_versions[digest] = source.read_text(errors='replace')
        return state
    initial = snapshot()
    initial_dependencies = {path: list(value) for path, value in initial.items()
                            if Path(path).name in {'Cargo.toml', 'Cargo.lock'}}
    contract_identity = str(tree) + (':repository-scope' if repository_scope else '')
    contract_file = log_root / ('manifest-contract-' + hashlib.sha256(contract_identity.encode()).hexdigest() + '.json')
    if contract_file.exists():
        contract = json.loads(contract_file.read_text())
        manifest_contracts = {path: _canonical_contract(value)
                              for path, value in contract.get('manifests', contract).items()}
        initial_dependencies = contract.get('dependency_state', initial_dependencies)
    else:
        manifest_contracts = {path: _manifest_contract((tree / path).read_text())
                              for path in initial if Path(path).name == 'Cargo.toml'
                              and not (tree / path).is_symlink()}
        with tempfile.NamedTemporaryFile(mode='w', dir=log_root, prefix='.contract-', delete=False) as output:
            json.dump({'manifests': manifest_contracts, 'dependency_state': initial_dependencies},
                      output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        Path(output.name).replace(contract_file)
    protected_git = _git_state(tree)
    report = {'ok': False, 'changed_paths': [], 'commands': [], 'unresolved': [],
              'logs': str(logs), 'side_effects': [], 'warnings': [], 'dependency_paths': [], 'relocations': {}}
    invalid_contracts = [path for path, contract in manifest_contracts.items()
                         if not (tree / path).is_file() or (tree / path).is_symlink()
                         or not _manifest_matches(tree, path, contract)]
    invalid_contracts.extend(path for path in initial if Path(path).name == 'Cargo.toml'
                             and path not in manifest_contracts)
    if invalid_contracts and not repository_scope:
        report['unresolved'].append({'kind': 'scope', 'paths': invalid_contracts,
                                     'reason': 'Cargo 非依赖配置偏离该集成树首次验证时的约定'})
    candidates = set()
    for path in paths:
        relative = Path(path)
        if relative.is_absolute() or '..' in relative.parts or relative.as_posix() in ('.', ''):
            report['unresolved'].append({'kind': 'scope', 'path': str(path)})
        else:
            candidates.add(relative.as_posix())

    def checkpoint(before, *, dependencies=False):
        after = snapshot()
        changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
        moves = _rust_file_moves(tree, before, after, rust_versions) if dependencies else {}
        report['relocations'].update(moves)
        def allowed(path):
            if repository_scope:
                return True
            if path.endswith('.rs'):
                return True
            if is_paired_diagnostic(path, candidates | changed):
                return True
            if not dependencies:
                return False
            if Path(path).name == 'Cargo.lock':
                return True
            return (path in manifest_contracts and Path(path).name == 'Cargo.toml'
                    and (tree / path).is_file()
                    and _manifest_matches(tree, path, manifest_contracts[path]))
        invalid = sorted(path for path in changed if path.startswith('.codex/')
                         or not allowed(path)
                         or (not repository_scope and path not in after and path not in moves)
                         or (tree / path).is_symlink()
                         or any(parent.is_symlink() for parent in (tree / path).parents
                                if parent != tree and tree in parent.parents))
        if _git_state(tree) != protected_git:
            invalid.append('<git HEAD/index>')
        if invalid:
            report['unresolved'].append({'kind': 'scope', 'paths': invalid})
        dependency_errors = dependency_repairs.validate() if dependency_repairs is not None else []
        report['unresolved'].extend(dependency_errors)
        candidates.update(path for path in changed if repository_scope or path.endswith(('.rs', '.stderr')))
        candidates.update(moves.values())
        return after, changed, not invalid and not dependency_errors

    seen_failures = {'alignment': set(), 'syntax': set()}
    last_repair = {}
    pending_failures = {}
    state_identity = str(tree)
    state_file = log_root / ('validation-repairs-' + hashlib.sha256(state_identity.encode()).hexdigest() + '.json')
    try:
        repair_state = _read_repair_state(state_file, state_identity)
    except (OSError, ValueError) as error:
        report['unresolved'].append({'kind': 'repair-state', 'reason': str(error)})
        repair_state = None

    def repair_input_key(signature):
        value = {'failure': signature, 'project': snapshot(), 'environment': process_env,
                 'dependencies': dependency_repairs.capture() if dependency_repairs is not None else None}
        return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()

    def persist_repair_state():
        try:
            _repair_state_directory(runtime, tree)
            _write_repair_state(state_file, repair_state)
            return True
        except (OSError, ValueError) as error:
            report['unresolved'].append({'kind': 'repair-state', 'reason': str(error)})
            return False

    def can_repair(stage, records):
        signature = tuple(sorted((item.get('cwd', str(tree)), tuple(item['command']),
                                  _failure_signature(item['log'], tree)) for item in records))
        key = repair_input_key(signature)
        persisted = repair_state['stages'][stage]
        if not allow_repair:
            reason = 'repair-disabled'
        elif signature in seen_failures[stage]:
            reason = 'repeated-diagnostic' if last_repair.get(stage, {}).get('changed') else 'no-progress'
        elif persisted['attempts'] >= 16:
            reason = 'diagnostic-batch-limit'
        elif key in persisted['inputs']:
            reason = 'no-progress'
        else:
            reason = None
        if reason:
            report['unresolved'].append({'kind': 'no-progress' if reason == 'no-progress' else stage,
                'reason': reason, 'logs': [item['log'] for item in records],
                'agent': last_repair.get(stage)})
            return False
        seen_failures[stage].add(signature)
        pending_failures[stage] = signature
        persisted['attempts'] += 1
        persisted['inputs'].append(key)
        # Reserve durably before entering an agent, including interrupted calls.
        return persist_repair_state()

    def execute(name, command, number, *, directory=None):
        log = logs / f'{name}-{number:02d}.log'
        label = '全项目 align-ci' if name == 'alignment' else f'编译器纯语法检查 {command[-1]}'
        print(f'  {label} 开始；日志：{log}', flush=True)
        with log.open('wb') as output:
            try:
                outcome = subprocess.run(command, cwd=directory or tree, env=process_env,
                                         stdout=output, stderr=subprocess.STDOUT)
                code = outcome.returncode
            except OSError as error:
                output.write(f'{error}\n'.encode())
                code = 127
        record = {'name': name, 'command': command, 'exit_code': code, 'log': str(log),
                  'cwd': str(directory or tree)}
        report['commands'].append(record)
        print(f'  {label} {"完成" if code == 0 else f"失败（退出码 {code}）"}；日志：{log}', flush=True)
        return record

    def repair(stage, record, number, before):
        log = logs / f'{stage}-repair-{number:02d}.log'
        command = ['codex', 'exec', '--ephemeral', '-C', str(tree),
                   '--output-last-message', str(log.with_suffix('.md'))]
        if model:
            command.extend(['--model', model])
        command.append('-')
        prompt = (f'集成树 {tree} 的 {stage} 检查失败。请完整阅读日志 {record["log"]}，'
                  '分析并修复导致检查失败的根因，包括类型冲突、Clippy 诊断及合并引入的问题。'
                  'align-ci.sh 必须整体成功，不能把风格整理后的 Clippy 失败降为提示或跳过。'
                  '保持行为与公共 API，不得规避诊断、禁用检查或修改 Git HEAD/index。')
        if stage == 'alignment':
            prompt += ('DOC-001 问题按日志中对应文件的完整建议文件头修正，保留其他源码。'
                       '保留建议中的合法年份，按诊断说明填充剩余年份占位符。'
                       f'该日志的实际工作目录为 {record["cwd"]}。'
                       '若日志未展开建议，用对应项目的 .infra/bin/style-analyze.sh 取得该文件的 diagnostics.help。'
                       'Analyzer 报告版权配置或模板阻断时，记录实际来源及原因。')
        if repository_scope:
            prompt += ('本次使用 --fix：你自行决定修复方式，可以新增、删除、移动、重命名或修改当前项目中的文件，'
                       '包括其他 crate、Cargo.toml、Cargo.lock 和文档，不以 Analyzer 命中清单或文件类型限制改动范围。'
                       '完整读取相关文件并保留项目功能和预期错误契约；不得修改 .codex 审查输入、Git 元数据或原仓库。')
            if stage == 'alignment':
                prompt += ('可以运行项目 alignment、Cargo/Clippy 和依赖诊断；必须使用调度器原始环境，'
                           '缺少真实外部环境时如实报告，不伪造输入或禁用检查。'
                           'alignment 入口及工作目录：' + json.dumps(
                               [str(root) for root in _alignment_roots(tree, candidates)], ensure_ascii=False)
                           + '。调度器会独立复验。')
            else:
                prompt += '不要运行 Cargo、Clippy、fuzz、alignment 或安装工具链，调度器会复验纯语法。'
        elif stage == 'alignment':
            prompt += '不得直接删除文件。'
            prompt += ('alignment 入口及工作目录：' + json.dumps(
                [str(root) for root in _alignment_roots(tree, candidates)], ensure_ascii=False)
                       + '。可以运行 .infra/bin/align-ci.sh、Cargo/Clippy 及依赖诊断，alignment 须在上述对应目录执行。'
                       '允许为修复模块所有权冲突而将普通 Rust 文件在同目录改名；测试文件也可在默认模块目录间按完整原文迁移，必须同步模块声明和引用，'
                       '保留原有声明及实现并说明改名前后路径；不得借改名丢弃代码或覆盖已有目标文件。'
                       '请连续修复后续暴露的问题并自行验证整个 alignment 成功，再返回；调度器仍会独立复验。'
                       '验收必须使用调度器传入的相同环境和原始命令；'
                       '子命令临时 export 或环境前缀不会传回调度器，不能据此宣称验收通过。'
                       '缺少真实原生 SDK、准备清单或运行库时如实报告环境阻塞；'
                       '不得伪造清单，或使用 libc、空文件、假库和禁用 feature 等方式绕过原生构建。'
                       '允许修改当前项目及下面列出的本地依赖隔离快照中的 Rust 源码、与实际改动 Rust 源码配套的同名 .stderr 诊断快照，以及解决本次失败必需的已有 Cargo.toml 依赖表、随源码移动需要修正的 lib/bin/test/bench/example 入口 path、为 tests/benches/examples 中实际文件补充的 test/bench/example 目标登记，以及 Cargo.lock。'
                       '优先修复真实依赖冲突，不得用绕过预算、反序列化或其他运行逻辑代替依赖一致性修复。'
                       '既有构建目标的名称和执行选项必须保留；不得删除目标或禁用测试，新测试不得设置 harness=false；入口 path 必须指向项目内存在的普通 Rust 文件。不得改包名、包版本、edition、feature 定义、workspace 成员或其他配置，'
                       '本地路径依赖和基础设施配置依赖由调度器统一准备；不得改成机器绝对路径，不得手动 clone、建立或删除 .git、建立指向原仓库的链接。'
                       '如新增路径引入尚未列出的依赖，返回当前改动及诊断，由调度器准备并自动扩展下一轮修复范围，无须再次请求授权。'
                       '不做无关依赖升级，不得直接修改原依赖仓库或修复基线，不安装工具链。'
                       '依赖修复会在检查通过后由调度器三方合回对应原仓库，须保留行为和公共 API。')
        else:
            prompt += ('不得直接删除文件。只允许修改或新增当前项目普通 Rust 源文件及与其实际改动配套的同名 .stderr 诊断快照；保留预期错误契约。不得修改 Cargo.toml/Cargo.lock 或其他非 Rust 文件。'
                       '不要运行 Cargo、Clippy、fuzz、alignment 或安装工具链，调度器会复验纯语法。')
        if stage == 'alignment' and dependency_repairs is not None:
            prompt += '可修复依赖快照列表：' + json.dumps(
                [{'tree': name, 'original': item['source']}
                 for name, item in dependency_repairs.records.items()], ensure_ascii=False)
        before_local = dependency_repairs.capture() if dependency_repairs is not None else None
        print(f'  {stage} 启动修复 agent；检查日志：{record["log"]}；会话日志：{log}', flush=True)
        try:
            outcome = run_codex(command, log, prompt, process_env)
            code = outcome.returncode
        except OSError as error:
            log.write_text(str(error))
            code = 127
        report['commands'].append({'name': f'{stage}-repair', 'command': command,
                                   'exit_code': code, 'log': str(log)})
        after, changed, valid = checkpoint(before, dependencies=stage == 'alignment')
        key = repair_input_key(pending_failures[stage])
        if key not in repair_state['stages'][stage]['inputs']:
            repair_state['stages'][stage]['inputs'].append(key)
        if not persist_repair_state():
            return False
        if not valid:
            return False
        if code:
            report['unresolved'].append({'kind': 'agent', 'log': str(log), 'exit_code': code})
            return False
        local_changed = dependency_repairs is not None and before_local != dependency_repairs.capture()
        message = log.with_suffix('.md')
        last_repair[stage] = {'changed': bool(changed) or local_changed, 'log': str(log),
            'summary': message.read_text(errors='replace')[-4000:] if message.exists() else ''}
        if not changed and not local_changed:
            print(f'  {stage} 修复 agent 未修改源码；先独立复验检查结果，再判断是否无进展。', flush=True)
        return True

    if alignment and not report['unresolved']:
        attempt = 0
        while True:
            if prepare_environment is not None:
                try:
                    prepare_environment()
                except (OSError, ValueError, RuntimeError) as error:
                    report['unresolved'].append({'kind': 'environment', 'reason': str(error)})
                    break
            try:
                directories = _alignment_roots(tree, candidates)
            except ValueError as error:
                report['unresolved'].append({'kind': 'environment', 'reason': str(error)})
                break
            for directory in directories:
                attempt += 1
                before = snapshot()
                record = execute('alignment', ['./.infra/bin/align-ci.sh'], attempt, directory=directory)
                after_command = snapshot()
                for path in sorted(before.keys() | after_command.keys()):
                    if Path(path).name != 'Cargo.lock' or before.get(path) == after_command.get(path):
                        continue
                    target = tree / path
                    if (target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                                   if parent != tree and tree in parent.parents)):
                        continue  # The regular scope checkpoint rejects unsafe paths.
                    artifact = logs / f'alignment-{attempt:02d}-lockfiles' / path
                    artifact.parent.mkdir(parents=True, exist_ok=True)
                    if target.is_file():
                        artifact.write_bytes(target.read_bytes())
                    report['side_effects'].append({'path': path, 'artifact': str(artifact), 'restored': False})
                    print(f'  alignment 锁文件更新已保留并逐轮归档：{path}；记录：{artifact}', flush=True)
                after, _, valid = checkpoint(before, dependencies=True)
                if not valid or record['exit_code']:
                    break
            if not valid:
                break
            if not record['exit_code']:
                break
            environment_failure = _alignment_environment_failure(record)
            if environment_failure is not None:
                report['unresolved'].append(environment_failure)
                break
            if not can_repair('alignment', [record]):
                break
            if not repair('alignment', record, attempt, after):
                break

    if not report['unresolved']:
        installed = _installed_nightlies(tree, process_env)
        if not installed:
            report['unresolved'].append({'kind': 'unverifiable', 'reason': '没有已安装 nightly，无法验证纯语法；禁止自动安装'})
        else:
            # Reparsing the full candidate set also covers Rust helpers added by repairs.
            attempt = 0
            while True:
                attempt += 1
                failures = []
                for relative in sorted(candidates):
                    if not relative.endswith('.rs'):
                        continue
                    path = tree / relative
                    if not path.exists():
                        continue
                    if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(tree):
                        report['unresolved'].append({'kind': 'scope', 'path': relative})
                        continue
                    try:
                        edition, configured = _manifest_config(tree, relative)
                        channel = next((entry for entry in installed
                            if configured and (entry == configured or entry.startswith(configured + '-'))), None)
                        if configured and not channel:
                            raise ValueError(f'配置 nightly 未安装：{configured}；无法验证，禁止自动安装')
                        channel = channel or next((entry for entry in installed
                            if entry == 'nightly' or entry.startswith('nightly-x86_')
                            or entry.startswith('nightly-aarch64-')), installed[0])
                        command = ['rustc', f'+{channel}', '-Zunpretty=ast-tree', '--edition', edition, relative]
                        record = execute('syntax', command, len(report['commands']) + 1)
                        if record['exit_code']:
                            failures.append(record)
                    except (ValueError, OSError, tomllib.TOMLDecodeError) as error:
                        report['unresolved'].append({'kind': 'unverifiable', 'path': relative, 'reason': str(error)})
                if report['unresolved'] or not failures:
                    break
                if not can_repair('syntax', failures):
                    break
                failed = dict(failures[0])
                failed['log'] = str(logs / f'syntax-failures-{attempt:02d}.log')
                Path(failed['log']).write_text('\n'.join(
                    f'### {item["command"][-1]}\n' + Path(item['log']).read_text(errors='replace')
                    for item in failures))
                if not repair('syntax', failed, attempt, snapshot()):
                    break

    final, _, _ = checkpoint(initial, dependencies=alignment)
    report['dependency_paths'] = sorted(path for path in initial_dependencies.keys() | final.keys()
        if alignment and Path(path).name in {'Cargo.toml', 'Cargo.lock'} and path in final
        and initial_dependencies.get(path) != list(final[path]))
    report['changed_paths'] = sorted(path for path in candidates
                                   if repository_scope or ((path.endswith(('.rs', '.stderr')) or path == '.infra/style/exceptions.toml')
                                   and (path in final or path in report['relocations'])))
    if dependency_repairs is not None:
        report['local_dependency_repairs'] = dependency_repairs.changes()
    report['ok'] = not report['unresolved']
    for item in report['unresolved']:
        print('  最终风格检查阻塞：' + json.dumps(item, ensure_ascii=False), flush=True)
    (logs / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    return report

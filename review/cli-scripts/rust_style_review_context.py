"""Stage locally available dependency sources for read-only style decisions."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tomllib

from rust_style_review_toml import parse as parse_manifest

CONTEXT = Path('.codex/rust-style-dependencies')
INDEX = (CONTEXT / 'index.json').as_posix()


def compatible_index_change(tree, expected, current, read_paths):
    """Accept metadata changes only when all actually read source roots survive."""
    if not expected or not current or expected.get('mode') != current.get('mode'):
        return False
    old_digest = expected.get('digest', '')
    if not re.fullmatch(r'[0-9a-f]{64}', old_digest):
        return False
    try:
        data = (tree / INDEX).read_bytes()
        if hashlib.sha256(data).hexdigest() != current.get('digest'):
            return False
        new = json.loads(data)
        archive = tree / CONTEXT / 'indexes' / (old_digest + '.json')
        if archive.is_file() and not archive.is_symlink():
            old_data = archive.read_bytes()
            if hashlib.sha256(old_data).hexdigest() != old_digest:
                return False
            old = json.loads(old_data)
        else:
            # The first rust-src migration did not retain index contents. Recover
            # only if removing that one additive field reproduces the exact hash.
            old = {key: value for key, value in new.items() if key != 'standard_library'}
            old_data = (json.dumps(old, ensure_ascii=False, indent=2) + '\n').encode()
            if hashlib.sha256(old_data).hexdigest() != old_digest:
                return False
        def used(record):
            root = record.get('root')
            return root and any(path == root or path.startswith(root.rstrip('/') + '/')
                                for path in read_paths)
        def identity(record):
            return tuple(record.get(key) for key in ('package', 'version', 'root', 'digest'))
        available = {identity(record) for record in new.get('dependencies', [])}
        if any(used(record) and identity(record) not in available
               for record in old.get('dependencies', [])):
            return False
        standard = old.get('standard_library', {})
        if used(standard) and identity(standard) != identity(new.get('standard_library', {})):
            return False
        additional = new.get('standard_library', {}).get('additional_sources', {})
        if any(used(record) and identity(record) != identity(additional.get(name, {}))
               for name, record in standard.get('additional_sources', {}).items()):
            return False
        locks = {record.get('digest') for record in new.get('locks', [])}
        if any(record.get('snapshot') in read_paths and record.get('digest') not in locks
               for record in old.get('locks', [])):
            return False
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _document(path):
    return parse_manifest(path.read_text(encoding='utf-8'))


def _dependencies(document):
    for section in ('dependencies', 'dev-dependencies', 'build-dependencies'):
        for alias, value in document.get(section, {}).items():
            yield alias, {'version': value} if isinstance(value, str) else value
    for value in document.get('target', {}).values():
        yield from _dependencies(value)
    if 'workspace' in document:
        yield from _dependencies(document['workspace'])


def _package(manifest):
    package = _document(manifest).get('package', {})
    version = package.get('version')
    if isinstance(version, dict) and version.get('workspace'):
        for parent in manifest.parent.parents:
            root = parent / 'Cargo.toml'
            if root.is_file():
                version = _document(root).get('workspace', {}).get('package', {}).get('version')
                if isinstance(version, str):
                    break
    return package.get('name'), version


def _write(tree, relative, data, owned):
    target = tree / relative
    if target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                 if parent != tree and tree in parent.parents):
        raise ValueError(f'依赖审查上下文不能是符号链接：{target}')
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or target.read_bytes() != data:
        target.write_bytes(data)
    owned.add(relative.as_posix())


def _standard_library_context(tree, owned):
    # Resolve the selected toolchain without invoking an auto-installing proxy.
    try:
        outcome = subprocess.run(['rustup', 'which', 'rustc'], cwd=tree,
                                 capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {'missing': '无法定位已安装的项目工具链及 rust-src；不自动安装'}
    if outcome.returncode:
        return {'missing': '项目工具链未安装或不可用，无法提供对应 rust-src；不自动安装'}
    compiler = Path(outcome.stdout.strip())
    library = compiler.parent.parent / 'lib/rustlib/src/rust/library'
    if not (library / 'core/src').is_dir():
        try:
            installed = subprocess.run(
                ['rustup', 'component', 'add', 'rust-src', '--toolchain', compiler.parent.parent.name],
                cwd=tree, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as error:
            return {'compiler': str(compiler), 'missing': f'自动安装 rust-src 失败：{error}'}
        if installed.returncode:
            return {'compiler': str(compiler), 'missing': f'自动安装 rust-src 失败：{installed.stderr.strip()}'}
    contents = {}
    for package in ('core', 'alloc', 'std'):
        for path in sorted((library / package / 'src').rglob('*.rs')):
            if path.is_file() and path.resolve().is_relative_to(library.resolve()):
                contents[path.relative_to(library).as_posix()] = path.read_bytes()
    if not contents:
        return {'compiler': str(compiler), 'missing': '安装后项目工具链仍未提供 rust-src'}
    digest = hashlib.sha256()
    for relative, data in sorted(contents.items()):
        digest.update(relative.encode() + b'\0' + hashlib.sha256(data).digest())
    root = CONTEXT / 'rust-library' / digest.hexdigest()
    for relative, data in contents.items():
        _write(tree, root / relative, data, owned)
    record = {'compiler': str(compiler), 'source': str(library),
              'root': root.as_posix(), 'digest': digest.hexdigest()}
    # Keep the existing core/alloc/std content address stable when adding sources.
    extra = {}
    for path in sorted((library / 'proc_macro/src').rglob('*.rs')):
        if path.is_file() and path.resolve().is_relative_to(library.resolve()):
            extra[path.relative_to(library).as_posix()] = path.read_bytes()
    if extra:
        extra_digest = hashlib.sha256()
        for relative, data in sorted(extra.items()):
            extra_digest.update(relative.encode() + b'\0' + hashlib.sha256(data).digest())
        extra_root = CONTEXT / 'rust-library' / extra_digest.hexdigest()
        for relative, data in extra.items():
            _write(tree, extra_root / relative, data, owned)
        record['additional_sources'] = {'proc_macro': {
            'root': extra_root.as_posix(), 'digest': extra_digest.hexdigest()}}
    else:
        record['additional_sources'] = {'proc_macro': {'missing': '项目 rust-src 未提供 proc_macro 源码'}}
    return record


def install_dependency_context(tree: Path) -> set[str]:
    """Use original path dependencies and exact locked versions, never run Cargo.

    Copies are scheduler-owned inputs, not dependency changes to merge back.
    Package name/version and source provenance remain visible in the index.
    """
    worktrees = subprocess.check_output(
        ['git', '-C', str(tree), 'worktree', 'list', '--porcelain', '-z']).split(b'\0')
    original = Path(os.fsdecode(next(line[9:] for line in worktrees if line.startswith(b'worktree '))))
    raw = subprocess.check_output(['git', '-C', str(tree), 'ls-files', '--cached', '--others',
                                   '--exclude-standard', '-z'])
    manifests = sorted({tree / os.fsdecode(path) for path in raw.split(b'\0')
                        if path and Path(os.fsdecode(path)).name == 'Cargo.toml'
                        and not set(Path(os.fsdecode(path)).parts) & {'.codex', 'target', 'vendor'}})
    siblings = []
    for candidate in sorted(original.parent.glob('*/Cargo.toml')):
        if candidate.is_symlink():
            continue
        try:
            siblings.append((*_package(candidate), candidate.parent))
        except (OSError, ValueError):
            continue
    cargo = Path(os.environ.get('CARGO_HOME', Path.home() / '.cargo'))
    records, missing, owned, seen, lock_records = [], [], set(), set(), {}
    inherited_locks, source_manifests = {}, {}
    for manifest in manifests:
        if not manifest.is_file():
            continue
        document = _document(manifest)
        locks = inherited_locks.get(manifest, [])
        for directory in (() if manifest in inherited_locks else (manifest.parent, *manifest.parent.parents)):
            if directory != tree and tree not in directory.parents:
                break
            lock = directory / 'Cargo.lock'
            if not lock.is_file():
                lock = original / directory.relative_to(tree) / 'Cargo.lock'
            if lock.is_file():
                data = lock.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                relative = CONTEXT / 'locks' / (digest + '.lock')
                _write(tree, relative, data, owned)
                lock_records[str(lock)] = {'source': str(lock), 'digest': digest,
                                           'snapshot': relative.as_posix()}
                locks = tomllib.loads(data.decode()).get('package', [])
                break
        for alias, dependency in _dependencies(document):
            if not isinstance(dependency, dict) or dependency.get('workspace'):
                continue
            name = dependency.get('package', alias)
            if manifest in inherited_locks:
                owner_name, owner_version = _package(manifest)
                owners = [item for item in locks if item.get('name') == owner_name
                          and item.get('version') == owner_version]
                if len(owners) != 1 or not any(edge.split()[0] == name
                        for edge in owners[0].get('dependencies', []) if edge.split()):
                    # Do not expand a dependency's unused dev/optional packages
                    # merely because a version happens to be in the cache.
                    continue
            source = None
            version = None
            if isinstance(dependency.get('path'), str):
                local = (manifest.parent / dependency['path']).resolve()
                source = ((source_manifests[manifest].parent / dependency['path']).resolve()
                          if manifest in source_manifests else local if local.is_relative_to(tree) else (
                              original / manifest.relative_to(tree).parent / dependency['path']).resolve())
                if (source / 'Cargo.toml').is_file():
                    actual_name, version = _package(source / 'Cargo.toml')
                    if actual_name != name:
                        source = None
                else:
                    source = None
            else:
                matches = [item for item in locks if item.get('name') == name]
                exact = re.fullmatch(r'=\s*(\d+\.\d+\.\d+(?:-[\w.]+)?)',
                                     str(dependency.get('version', '')))
                if exact:
                    # Other versions may be present only for transitive dependencies.
                    matches = [item for item in matches if item['version'] == exact[1]]
                elif len({item['version'] for item in matches}) > 1:
                    # Cargo disambiguates direct edges when several versions of
                    # one package occur in the lockfile, including renamed deps.
                    owner_name, owner_version = _package(manifest)
                    owners = [item for item in locks if item.get('name') == owner_name
                              and item.get('version') == owner_version]
                    if len(owners) == 1:
                        revisions = {parts[1] for edge in owners[0].get('dependencies', [])
                                     if (parts := edge.split()) and parts[0] == name and len(parts) > 1}
                        if revisions:
                            matches = [item for item in matches if item['version'] in revisions]
                versions = {item['version'] for item in matches}
                if len(versions) == 1:
                    version = next(iter(versions))
                elif not versions and exact:
                    version = exact[1]
                # Multiple locked versions are deliberately not guessed.
                if version and not dependency.get('git'):
                    source = next((root for package, revision, root in siblings
                                   if package == name and revision == version), None)
                    if source is None:
                        for candidate in sorted((cargo / 'registry/src').glob(f'*/{name}-{version}/Cargo.toml')):
                            if _package(candidate) == (name, version):
                                source = candidate.parent
                                break
            identity = (name, version, str(source))
            if identity in seen:
                continue
            seen.add(identity)
            if source is None:
                missing.append({'package': name, 'version': version,
                                'manifest': manifest.relative_to(tree).as_posix()})
                continue
            if source.is_relative_to(tree):
                records.append({'package': name, 'version': version,
                                'source': str(source), 'root': source.relative_to(tree).as_posix()})
                continue
            if not isinstance(version, str) or not re.fullmatch(r'[\w.+-]+', name + '-' + version):
                raise ValueError(f'依赖源码包标识无效：{name} {version}')
            sources = [source / 'Cargo.toml', *sorted((source / 'src').rglob('*.rs'))]
            lib = _document(source / 'Cargo.toml').get('lib', {}).get('path')
            if isinstance(lib, str):
                sources.append(source / lib)
            contents = {}
            for item in sorted(set(sources)):
                if not item.is_file() or not item.resolve().is_relative_to(source.resolve()):
                    continue
                if item.is_symlink() or any(parent.is_symlink() for parent in item.parents
                                            if parent != source and source in parent.parents):
                    raise ValueError(f'依赖源码不能是符号链接：{item}')
                contents[item.relative_to(source).as_posix()] = item.read_bytes()
            digest = hashlib.sha256()
            for relative, data in sorted(contents.items()):
                digest.update(relative.encode() + b'\0' + hashlib.sha256(data).digest())
            # Keep old immutable snapshots for diagnosis, but never expose deleted
            # modules through the active index after a source revision changes.
            relative_root = CONTEXT / (name + '-' + version) / digest.hexdigest()
            for relative, data in contents.items():
                _write(tree, relative_root / relative, data, owned)
            records.append({'package': name, 'version': version,
                            'source': str(source), 'root': relative_root.as_posix(),
                            'digest': digest.hexdigest()})
            # Follow the same lockfile graph through copied package manifests:
            # public aliases such as axum::response::Response require axum-core
            # and its actual type owners, not only direct dependencies.
            copied_manifest = tree / relative_root / 'Cargo.toml'
            manifests.append(copied_manifest)
            inherited_locks[copied_manifest] = locks
            source_manifests[copied_manifest] = source / 'Cargo.toml'
    index = {'dependencies': records, 'missing': missing, 'locks': list(lock_records.values()),
             'standard_library': _standard_library_context(tree, owned),
             'usage': '本地源码上下文，仅供读取；同版本本地源码可能含未提交修改，不等同于已验证的发布包。'}
    data = (json.dumps(index, ensure_ascii=False, indent=2) + '\n').encode()
    target = tree / INDEX
    if target.is_symlink():
        raise ValueError(f'依赖审查上下文不能是符号链接：{target}')
    versions = [data]
    if target.is_file():
        versions.append(target.read_bytes())
    for version in versions:
        digest = hashlib.sha256(version).hexdigest()
        _write(tree, CONTEXT / 'indexes' / (digest + '.json'), version, owned)
    for archive in (tree / CONTEXT / 'indexes').glob('*.json'):
        if archive.is_symlink():
            raise ValueError(f'依赖审查上下文不能是符号链接：{archive}')
        owned.add(archive.relative_to(tree).as_posix())
    _write(tree, CONTEXT / 'index.json', data, owned)
    return owned

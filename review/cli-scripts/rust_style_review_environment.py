"""Preserve sibling Cargo path topology using private, resumable source snapshots."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import secrets
import tempfile
import subprocess
import tomllib
import re
from urllib.parse import urlsplit

from rust_style_review_toml import parse as parse_manifest

_EXCLUDED = {'.git', 'target', 'node_modules', '__pycache__'}
_MARKER = '.rust-review-dependency.json'


def _files(root, *, source_links=None):
    tracked_paths = None
    tracked = subprocess.run(['git', '-C', str(root), 'rev-parse', '--show-toplevel'],
                             capture_output=True, text=True)
    if tracked.returncode == 0 and Path(tracked.stdout.strip()).resolve() == root.resolve():
        files = subprocess.run(['git', '-C', str(root), 'ls-files', '--cached', '--others',
                                '--exclude-standard', '-z'], check=True, capture_output=True)
        owned = subprocess.run(['git', '-C', str(root), 'ls-files', '--cached', '-z'],
                               check=True, capture_output=True)
        tracked_paths = {os.fsdecode(item) for item in owned.stdout.split(b'\0') if item}
        candidates = [root / os.fsdecode(item) for item in files.stdout.split(b'\0') if item]
        # Keep an existing ignored lockfile as part of the dependency input.
        candidates += [path.parent / 'Cargo.lock' for path in candidates if path.name == 'Cargo.toml']
    else:
        candidates = []
        for directory, children, names in os.walk(root, followlinks=False):
            children[:] = [name for name in children if name not in _EXCLUDED]
            candidates.extend(Path(directory) / name for name in children + names)
    for item in sorted(set(candidates)):
        if item.name in _EXCLUDED or item.name == _MARKER:
            continue
        # An untracked root self-alias is a local navigation convenience.
        # Never follow or copy it into a dependency snapshot.
        if (item.is_symlink() and item.parent == root and item.name == root.name
                and tracked_paths is not None and item.name not in tracked_paths
                and item.resolve() == root.resolve()):
            continue
        if any(parent.is_symlink() for parent in item.parents
               if parent != root and root in parent.parents):
            raise ValueError(f'依赖快照不允许符号链接，以免修改原仓库：{item}')
        if item.is_symlink():
            if source_links is None or os.path.isabs(os.readlink(item)):
                raise ValueError(f'依赖快照不允许符号链接，以免修改原仓库：{item}')
            source_links.append(item)
            continue
        if item.is_file():
            yield item


def _snapshot_inputs(root):
    """Resolve aliases only against visible inputs, never copy through a link."""
    links = []
    files = set(_files(root, source_links=links))
    inputs = {path: path for path in files}
    for link in links:
        try:
            target = link.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise ValueError(f'依赖快照符号链接无法解析：{link}') from error
        if target in files and link.suffix != '.rs' and link.name not in ('Cargo.toml', 'Cargo.lock'):
            inputs[link] = target
        elif target != root and root in target.parents and any(target in path.parents for path in files):
            # Directory aliases duplicate an already included subtree.
            continue
        else:
            raise ValueError(f'依赖快照不允许符号链接，以免修改原仓库：{link}')
    return inputs


def _dependency_paths(document):
    for key in ('dependencies', 'dev-dependencies', 'build-dependencies'):
        for dependency in document.get(key, {}).values():
            if isinstance(dependency, dict) and isinstance(dependency.get('path'), str):
                yield dependency['path']
    if 'workspace' in document:
        yield from _dependency_paths(document['workspace'])
    for target in document.get('target', {}).values():
        yield from _dependency_paths(target)
    for patch in document.get('patch', {}).values():
        yield from _dependency_paths({'dependencies': patch})
    if 'replace' in document:
        yield from _dependency_paths({'dependencies': document['replace']})


def _project_alias(repo, tree, runtime, alias=None):
    """Map project back-edges to the single active integration tree.

    The link never points at the live repository. A journal records owned link
    targets before replacement so resume can recover either side of a crash.
    Unowned paths and links are never replaced.
    """
    alias = alias or runtime / repo.name
    if (runtime not in alias.parents or any(parent.is_symlink() for parent in alias.parents
                                            if parent != runtime and runtime in parent.parents)):
        raise ValueError(f'项目回指映射不在隔离目录内：{alias}')
    alias.parent.mkdir(parents=True, exist_ok=True)
    if alias == tree:
        return
    journal = runtime / ('.project-alias-' + hashlib.sha256(str(alias).encode()).hexdigest() + '.json')
    if journal.is_symlink():
        raise ValueError(f'项目回指映射记录被其他内容占用：{journal}')
    record = json.loads(journal.read_text()) if journal.exists() else {
        'source': str(repo), 'alias': str(alias), 'targets': []}
    if (record.get('source') != str(repo) or record.get('alias') != str(alias)
            or not isinstance(record.get('targets'), list)
            or any(runtime not in Path(target).parents for target in record['targets'])):
        raise ValueError(f'项目回指映射记录无效，保留现场：{journal}')
    if alias.exists() or alias.is_symlink():
        previous = os.path.abspath(alias.parent / os.readlink(alias)) if alias.is_symlink() else None
        if previous not in record['targets']:
            raise ValueError(f'项目回指映射位置已被其他内容占用，保留现场：{alias}')
        if previous == str(tree):
            return
    if (runtime not in tree.parents or tree.is_symlink() or not tree.is_dir()
            or any(parent.is_symlink() for parent in tree.parents
                   if parent != runtime and runtime in parent.parents)):
        raise ValueError(f'项目回指只能指向运行目录内的集成树：{tree}')
    if str(tree) not in record['targets']:
        record['targets'].append(str(tree))
    with tempfile.NamedTemporaryFile(mode='w', dir=runtime, prefix='.project-alias-record-', delete=False) as output:
        json.dump(record, output, ensure_ascii=False)
        output.flush()
        os.fsync(output.fileno())
    Path(output.name).replace(journal)
    temporary = runtime / ('.project-link-' + secrets.token_hex(12))
    try:
        temporary.symlink_to(tree, target_is_directory=True)
        temporary.replace(alias)
    finally:
        if temporary.is_symlink():
            temporary.unlink()
    print(f'  本地依赖回指映射：{alias} → {tree}（隔离集成树）', flush=True)


def _projected(runtime, source):
    return runtime / 'dependency-layout' / source.relative_to(source.anchor)


def _integration_location(repo, entry, runtime):
    mirror = runtime / 'integration-layout' / entry.name
    return mirror / repo.relative_to(repo.anchor)


def _integration_journal(runtime, entry):
    return runtime / ('.integration-layout-' + hashlib.sha256(str(entry).encode()).hexdigest() + '.json')


def restore_integration_layout(runtime, entry, repo, head):
    """Validate and reconnect only a journaled integration move, including crash recovery."""
    journal = _integration_journal(runtime, entry)
    if not journal.exists() and not journal.is_symlink():
        return False
    if repo is None or entry.parent != runtime or journal.is_symlink():
        raise ValueError(f'集成工作树映射记录无效：{journal}')
    repo = Path(repo).resolve()
    target = _integration_location(repo, entry, runtime)
    expected = {'source': str(repo), 'entry': str(entry), 'target': str(target), 'head': head}
    if json.loads(journal.read_text()) != expected:
        raise ValueError(f'集成工作树映射记录不符：{journal}')
    if target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                  if parent != runtime and runtime in parent.parents):
        raise ValueError(f'集成工作树镜像位置被占用：{target}')
    if entry.is_dir() and not entry.is_symlink() and not target.exists():
        return False  # Journal published, but Git has not moved the worktree yet.
    common = ('rev-parse', '--path-format=absolute', '--git-common-dir')
    if (not target.is_dir() or not _is_git_root(target)
            or _git(target, 'rev-parse', 'HEAD').decode().strip() != head
            or _git(target, *common).strip() != _git(repo, *common).strip()):
        raise ValueError(f'集成工作树迁移目标归属或 HEAD 不符：{target}')
    if entry.is_symlink() and Path(os.path.abspath(entry.parent / os.readlink(entry))) != target:
        raise ValueError(f'集成工作树映射被其他内容占用：{entry}')
    if entry.exists() and not entry.is_symlink():
        raise ValueError(f'集成工作树映射位置被其他内容占用：{entry}')
    _project_alias(repo, target, runtime, alias=entry)
    return True


def _relocate_integration(repo, tree, runtime):
    if tree.parent != runtime or not re.fullmatch(r'integration(?:-v3-[1-9][0-9]*)?', tree.name):
        raise ValueError(f'不能迁移非受管理的集成工作树：{tree}')
    common = ('rev-parse', '--path-format=absolute', '--git-common-dir')
    if not _is_git_root(tree) or _git(tree, *common).strip() != _git(repo, *common).strip():
        raise ValueError(f'集成工作树不属于原仓库：{tree}')
    target = _integration_location(repo, tree, runtime)
    if (target.exists() or target.is_symlink()
            or any(parent.is_symlink() for parent in target.parents
                   if parent != runtime and runtime in parent.parents)):
        raise ValueError(f'集成工作树镜像位置被占用：{target}')
    journal = _integration_journal(runtime, tree)
    record = {'source': str(repo), 'entry': str(tree), 'target': str(target),
              'head': _git(tree, 'rev-parse', 'HEAD').decode().strip()}
    if journal.is_symlink() or (journal.exists() and json.loads(journal.read_text()) != record):
        raise ValueError(f'集成工作树映射记录不符：{journal}')
    with tempfile.NamedTemporaryFile(mode='w', dir=runtime, prefix='.integration-layout-', delete=False) as output:
        json.dump(record, output)
        output.flush()
        os.fsync(output.fileno())
    Path(output.name).replace(journal)
    target.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, 'worktree', 'move', str(tree), str(target))
    _project_alias(repo, target, runtime, alias=tree)
    print(f'  集成工作树迁入隔离镜像布局：{tree} → {target}', flush=True)
    return target


def _integration_mirror(repo, tree, runtime):
    root = runtime / 'integration-layout'
    if root not in tree.parents:
        return None
    entry = runtime / tree.relative_to(root).parts[0]
    if tree != _integration_location(repo, entry, runtime):
        raise ValueError(f'集成工作树镜像布局不符：{tree}')
    head = _git(tree, 'rev-parse', 'HEAD').decode().strip()
    if not restore_integration_layout(runtime, entry, repo, head):
        raise ValueError(f'集成工作树镜像缺少迁移记录：{tree}')
    return root / entry.name


def _snapshot_location(runtime, source, expected_url):
    """Upgrade disposable flat snapshots without losing edits or rewriting manifests."""
    flat, projected = runtime / source.name, _projected(runtime, source)
    if projected.is_symlink() or any(parent.is_symlink() for parent in projected.parents
                                     if parent != runtime and runtime in parent.parents):
        raise ValueError(f'依赖隔离布局被符号链接占用：{projected}')
    if flat.exists() and not flat.is_symlink():
        if projected.exists():
            raise ValueError(f'依赖隔离布局同时存在两个快照，保留现场：{flat}: {projected}')
        marker = flat / _MARKER
        if marker.is_symlink():
            raise ValueError(f'依赖快照标识路径被其他内容占用：{marker}')
        if not marker.exists():
            _adopt_clone(flat, source, expected_url)
        if json.loads(marker.read_text()).get('source') != str(source):
            raise ValueError(f'依赖快照来源不匹配，保留现场：{flat}')
        projected.parent.mkdir(parents=True, exist_ok=True)
        flat.rename(projected)
    if flat.is_symlink() and Path(os.path.abspath(flat.parent / os.readlink(flat))) != projected:
        raise ValueError(f'依赖快照映射被其他内容占用，保留现场：{flat}')
    if projected.exists() and not flat.is_symlink():
        marker = projected / _MARKER
        if marker.is_symlink() or not marker.is_file() or json.loads(marker.read_text()).get('source') != str(source):
            raise ValueError(f'依赖隔离布局来源不匹配，保留现场：{projected}')
        flat.symlink_to(projected, target_is_directory=True)
    projected.parent.mkdir(parents=True, exist_ok=True)
    return projected


def _dependency_source_root(repo, source):
    """Select a bounded root that preserves path edges for an external dependency."""
    try:
        suffix = source.relative_to(repo.parent)
    except ValueError:
        outcome = subprocess.run(['git', '-C', str(source), 'rev-parse', '--show-toplevel'],
                                 capture_output=True, text=True)
        if outcome.returncode == 0:
            git_root = Path(outcome.stdout.strip()).resolve()
            if source == git_root or git_root in source.parents:
                return git_root, source.relative_to(git_root)
        return source, Path()
    if not suffix.parts:
        raise ValueError(f'本地依赖指向仓库父目录，无法建立快照：{source}')
    return repo.parent / suffix.parts[0], Path(*suffix.parts[1:])


def _git(root, *args):
    outcome = subprocess.run(['git', '-C', str(root), *args], capture_output=True)
    if outcome.returncode:
        raise ValueError(f'依赖 Git 操作失败：{root}: {outcome.stderr.decode(errors="replace").strip()}')
    return outcome.stdout


def _is_git_root(root):
    outcome = subprocess.run(['git', '-C', str(root), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
    return outcome.returncode == 0 and Path(outcome.stdout.strip()).resolve() == root.resolve()


def _git_signature(root):
    if not (root / '.git').exists():
        return None
    if (root / '.git').is_symlink() or not _is_git_root(root):
        raise ValueError(f'依赖快照 Git 信息无效：{root}')
    commands = (('rev-parse', 'HEAD'), ('rev-parse', '--symbolic-full-name', 'HEAD'),
                ('ls-files', '--stage', '-v', '-z'), ('diff', '--cached', '--raw', '--no-abbrev'))
    return [hashlib.sha256(_git(root, *command)).hexdigest() for command in commands]


def _write_marker(root, metadata):
    with tempfile.NamedTemporaryFile(mode='w', dir=root, prefix='.rust-review-marker-', delete=False) as output:
        json.dump(metadata, output, ensure_ascii=False)
        output.flush()
        os.fsync(output.fileno())
    Path(output.name).replace(root / _MARKER)


def _manage_git(snapshot, source, metadata):
    if 'git' in metadata and not metadata.get('git_upgrade'):
        if metadata['git'] != _git_signature(snapshot):
            raise ValueError(f'依赖快照 HEAD/暂存状态发生变化：{snapshot}')
        return
    if _is_git_root(source):
        if (snapshot / '.git').is_symlink():
            raise ValueError(f'依赖快照 Git 路径为符号链接：{snapshot}')
        metadata['git_upgrade'] = True
        _write_marker(snapshot, metadata)
        # Initialize only the disposable snapshot. Fetching local objects and
        # loading its index never checks out or overwrites the visible files.
        _git(snapshot, 'init', '--quiet')
        _git(snapshot, 'fetch', '--quiet', '--no-tags', '--depth=1', str(source), 'HEAD')
        head = _git(snapshot, 'rev-parse', 'FETCH_HEAD').decode().strip()
        _git(snapshot, 'update-ref', 'HEAD', head)
        _git(snapshot, 'read-tree', head)
        metadata['git'] = _git_signature(snapshot)
    else:
        metadata['git'] = None
    metadata.pop('git_upgrade', None)
    _write_marker(snapshot, metadata)


def _origin(root):
    outcome = subprocess.run(['git', '-C', str(root), 'remote', 'get-url', 'origin'], capture_output=True, text=True)
    return outcome.stdout.strip() if outcome.returncode == 0 else None


def _remote_identity(value):
    if not value:
        return None
    if re.match(r'^[^/@]+@[^/:]+:', value):
        value = 'ssh://' + value.replace(':', '/', 1)
    parts = urlsplit(value)
    if parts.scheme in ('http', 'https', 'ssh', 'git') and parts.hostname:
        return parts.hostname.lower() + '/' + parts.path.strip('/').removesuffix('.git')
    if parts.scheme == 'file':
        return str(Path(parts.path).resolve())
    if not parts.scheme:
        return str(Path(value).resolve())
    return value


def _configured_edges(root):
    config = root / '.infra/ci/local-path-dependencies.tsv'
    if config.is_symlink() or any(parent.is_symlink() for parent in config.parents
                                  if parent != root and root in parent.parents):
        raise ValueError(f'本地依赖配置不能是符号链接：{config}')
    if not config.is_file():
        return []
    edges = []
    for number, line in enumerate(config.read_text().splitlines(), 1):
        if not line.strip() or line.startswith('#'):
            continue
        columns = line.split('\t')
        if (len(columns) != 3 or not columns[0].startswith('../')
                or any(not value.strip() for value in columns)):
            raise ValueError(f'本地依赖配置无效：{config}:{number}')
        edges.append((root / 'Cargo.toml', columns[0], columns[1]))
    return edges


def _adopt_clone(snapshot, source, expected_url):
    expected = {_remote_identity(expected_url or _origin(source)), _remote_identity(str(source))}
    expected.discard(None)
    if (not (snapshot / '.git').is_dir() or (snapshot / '.git').is_symlink()
            or not _is_git_root(snapshot) or _remote_identity(_origin(snapshot)) not in expected):
        raise ValueError(f'本地依赖快照位置被占用或 Git 来源不匹配，保留现场：{snapshot}')
    metadata = {'source': str(source), 'baseline': 'git-head', 'git': _git_signature(snapshot)}
    _write_marker(snapshot, metadata)
    print(f'  纳管已有基础设施依赖克隆（保留改动）：{snapshot} → {source}', flush=True)
    return metadata


def prepare_dependencies(repo, tree, runtime):
    """Snapshot reachable local projects; never link Cargo to live originals.

    Cargo and infrastructure dependency lists share one managed environment.
    Relative topology and visible source inputs survive resume; Git metadata is
    private so infrastructure recognizes the snapshots without recloning them.
    Existing clones require verified provenance; other occupied paths are retained.
    """
    repo, tree, runtime = (Path(path).resolve() for path in (repo, tree, runtime))
    layout_record = runtime / '.dependency-layout.json'
    if layout_record.is_symlink():
        raise ValueError(f'依赖隔离布局记录被占用：{layout_record}')
    layout = layout_record.exists()
    if layout and json.loads(layout_record.read_text()) != {'source_parent': str(repo.parent)}:
        raise ValueError(f'依赖隔离布局记录无效：{layout_record}')
    main_mirror = _integration_mirror(repo, tree, runtime)
    pending = [(repo, tree)]
    visited, result = set(), {}
    while pending:
        original, isolated = pending.pop()
        if isolated in visited:
            continue
        visited.add(isolated)
        files = list(_files(isolated))
        if isolated != tree:
            digest = hashlib.sha256()
            for path in sorted(files):
                digest.update(str(path.relative_to(isolated)).encode() + b'\0')
                digest.update(str(path.stat().st_mode).encode() + b'\0')
                digest.update(hashlib.sha256(path.read_bytes()).digest())
            result[str(isolated)] = {'source': str(original), 'digest': digest.hexdigest()}
        edges = _configured_edges(isolated)
        for manifest in (path for path in files if path.name == 'Cargo.toml'):
            try:
                document = parse_manifest(manifest.read_text())
            except tomllib.TOMLDecodeError as error:
                raise ValueError(f'无法解析本地依赖路径：{manifest}: {error}') from error
            edges.extend((manifest, relative, None) for relative in _dependency_paths(document))
        for manifest, relative, expected_url in edges:
            if Path(relative).is_absolute():
                raise ValueError(f'隔离验证不允许依赖原仓库绝对路径：{manifest}: {relative}')
            destination = Path(os.path.abspath(manifest.parent / relative))
            if destination == isolated or isolated in destination.parents:
                continue
            source = (original / manifest.relative_to(isolated).parent / relative).resolve()
            if source == repo or repo in source.parents:
                nested = source.relative_to(repo)
                project_alias = _projected(runtime, repo) if layout and isolated != tree else runtime / repo.name
                expected = project_alias / nested
                if destination != expected or not (tree / nested / 'Cargo.toml').is_file():
                    raise ValueError(f'本地依赖回指目标在集成树中不存在或布局不符：{manifest}: {relative}')
                _project_alias(repo, tree, runtime, alias=project_alias)
                continue
            if not (source / 'Cargo.toml').is_file():
                raise ValueError(f'原仓库本地依赖不存在：{source}/Cargo.toml（来自 {manifest}: {relative}）')
            source_root, within_root = _dependency_source_root(repo, source)
            flat_name = (source_root.relative_to(repo.parent).parts[0]
                         if source_root.is_relative_to(repo.parent) else source_root.name)
            flat = runtime / flat_name
            copy_root = (_snapshot_location(runtime, source_root, expected_url) if layout else flat)
            main_alias = (main_mirror / source_root.relative_to(source_root.anchor)) if main_mirror else flat
            expected = (main_alias if isolated == tree else copy_root) / within_root
            if destination != expected:
                if not layout:
                    if (runtime / 'dependency-layout').exists() or (runtime / 'dependency-layout').is_symlink():
                        raise ValueError(f'依赖隔离布局目录被占用：{runtime / "dependency-layout"}')
                    layout_record.write_text(json.dumps({'source_parent': str(repo.parent)}) + '\n')
                if isolated == tree and main_mirror is None:
                    relocated = _relocate_integration(repo, tree, runtime)
                    return prepare_dependencies(repo, relocated, runtime)
                if not layout:
                    return prepare_dependencies(repo, tree, runtime)
                raise ValueError(f'本地依赖相对目录布局不一致：{manifest}: {relative}')
            marker = copy_root / _MARKER
            if copy_root.exists() or copy_root.is_symlink():
                if copy_root.is_symlink():
                    raise ValueError(f'本地依赖快照位置已被其他内容占用，保留现场：{copy_root}')
                if marker.is_symlink():
                    raise ValueError(f'依赖快照标识路径被其他内容占用：{marker}')
                if not marker.exists():
                    metadata = _adopt_clone(copy_root, source_root, expected_url)
                elif marker.is_symlink() or json.loads(marker.read_text()).get('source') != str(source_root):
                    raise ValueError(f'本地依赖快照位置已被其他内容占用，保留现场：{copy_root}')
                else:
                    metadata = json.loads(marker.read_text())
                _manage_git(copy_root, source_root, metadata)
            else:
                source_files = _snapshot_inputs(source_root)
                staging = Path(tempfile.mkdtemp(prefix='.dependency-', dir=runtime)) / 'snapshot'
                staging.mkdir()
                for destination_file, source_file in source_files.items():
                    copied = staging / destination_file.relative_to(source_root)
                    copied.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_file, copied)
                list(_files(staging))
                metadata = {'source': str(source_root), 'baseline': 'visible'}
                _manage_git(staging, source_root, metadata)
                staging.rename(copy_root)
                print(f'  本地依赖隔离快照：{source_root} → {copy_root}', flush=True)
            if layout:
                _snapshot_location(runtime, source_root, expected_url)
            # Cargo can retain a dependency's lexical mirror path instead of
            # canonicalizing its symlink before resolving the next path edge.
            # Expose the entire reachable graph in the integration mirror.
            if main_mirror:
                _project_alias(source_root, copy_root, runtime, alias=main_alias)
            pending.append((source_root, copy_root))
    return result


class DependencyRepairs:
    """Track cumulative dependency repairs against immutable pre-repair files."""

    def __init__(self, repo, tree, runtime, *, read_only=False):
        self.repo, self.tree, self.runtime = (Path(path).resolve() for path in (repo, tree, runtime))
        self.records = {}
        self.read_only = read_only

    @staticmethod
    def _state(root):
        return {path.relative_to(root).as_posix():
                [path.stat().st_mode & 0o777, hashlib.sha256(path.read_bytes()).hexdigest()]
                for path in _files(root)}

    def prepare(self):
        environment = prepare_dependencies(self.repo, self.tree, self.runtime)
        for name, record in environment.items():
            snapshot = Path(name)
            # Keep the original flat key across layout upgrades so prior repair
            # baselines remain authoritative rather than accepting edits as new input.
            baseline_key = str(self.runtime / Path(record['source']).name)
            owner = self.runtime / 'dependency-repair-bases' / hashlib.sha256(baseline_key.encode()).hexdigest()
            metadata = owner / 'accepted' / 'baseline.json'
            if not metadata.exists():
                owner.mkdir(parents=True, exist_ok=True)
                stage = Path(tempfile.mkdtemp(prefix='.baseline-', dir=owner))
                baseline = stage / 'tree'
                baseline.mkdir()
                marker = json.loads((snapshot / _MARKER).read_text())
                if marker.get('baseline') == 'git-head':
                    from rust_style_review_merge import safe_path
                    for entry in _git(snapshot, 'ls-tree', '-r', '-z', 'HEAD').split(b'\0'):
                        if not entry:
                            continue
                        fields, raw_path = entry.split(b'\t', 1)
                        mode, kind, oid = fields.decode().split()
                        if kind != 'blob' or mode not in ('100644', '100755'):
                            continue
                        relative = safe_path(os.fsdecode(raw_path))
                        target = baseline / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(_git(snapshot, 'cat-file', 'blob', oid))
                        visible = snapshot / relative
                        permissions = visible.stat().st_mode & 0o666 if visible.is_file() else 0o644
                        target.chmod(permissions | (0o111 if mode == '100755' else 0))
                else:
                    for source in _files(snapshot):
                        target = baseline / source.relative_to(snapshot)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, target)
                state = self._state(baseline)
                # The record and file tree are published together, so a crash
                # cannot turn a partially captured baseline into accepted input.
                (stage / 'baseline.json').write_text(json.dumps({
                    'source': record['source'], 'state': state}) + '\n')
                published = owner / 'accepted'
                stage.rename(published)
                metadata = published / 'baseline.json'
            self.records[name] = {'source': record['source'], 'tree': name,
                                  'base_tree': str(metadata.parent / 'tree')}
        return environment

    def capture(self):
        return {name: self._state(Path(name)) for name in self.records}

    def validate(self):
        from rust_style_review_checks import _manifest_contract, _manifest_matches
        errors = []
        for name, record in self.records.items():
            tree, base = Path(name), Path(record['base_tree'])
            saved = json.loads((base.parent / 'baseline.json').read_text())
            if saved['source'] != record['source'] or self._state(base) != saved['state']:
                errors.append({'kind': 'dependency-scope', 'tree': name, 'reason': '依赖修复基线发生变化'})
                continue
            marker = tree / _MARKER
            metadata = json.loads(marker.read_text()) if marker.is_file() and not marker.is_symlink() else {}
            if (not marker.is_file() or marker.is_symlink()
                    or metadata.get('source') != record['source']
                    or metadata.get('git') != _git_signature(tree)):
                errors.append({'kind': 'dependency-scope', 'tree': name, 'reason': '依赖快照标识或 Git 状态发生变化'})
                continue
            current = self._state(tree)
            invalid = []
            for path in saved['state'].keys() | current.keys():
                if saved['state'].get(path) == current.get(path):
                    continue
                if self.read_only:
                    invalid.append(path)
                    continue
                allowed = path.endswith('.rs') or Path(path).name == 'Cargo.lock'
                if Path(path).name == 'Cargo.toml' and path in saved['state']:
                    allowed = _manifest_matches(tree, path, _manifest_contract((base / path).read_text()))
                if not allowed or path not in current or path.startswith('.codex/'):
                    invalid.append(path)
            if invalid:
                errors.append({'kind': 'dependency-scope', 'tree': name, 'paths': sorted(invalid)})
        return errors

    def changes(self):
        changes = []
        for name, record in sorted(self.records.items()):
            base = Path(record['base_tree'])
            saved = json.loads((base.parent / 'baseline.json').read_text())['state']
            current = self._state(Path(name))
            paths = sorted(path for path in saved.keys() | current.keys()
                           if saved.get(path) != current.get(path))
            if paths:
                changes.append(dict(record, paths=paths))
        return changes

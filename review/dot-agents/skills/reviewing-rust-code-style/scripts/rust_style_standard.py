#!/usr/bin/env python3
"""Fetch and pin the complete Rust standard from GitHub main; no bundled rules."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

REPOSITORY = 'https://github.com/qubit-ltd/rs-infra-style.git'
SOURCE = 'doc/style-standard'
TEMPLATE_SOURCE = 'templates'
REQUIRED = ('README.md', 'rust-coding-standard.md', 'rust-file-header.md', 'readme-structure.md')
_snapshot: Path | None = None
_process_lock = threading.RLock()


class RemoteUnavailable(RuntimeError):
    """The upstream main reference could not be queried."""


def _git(*args, cwd=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env['GIT_TERMINAL_PROMPT'] = '0'
    try:
        result = subprocess.run(['git', *map(str, args)], cwd=cwd, env=env,
                                capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f'远程规范 Git 操作失败：{error}') from error
    if result.returncode:
        raise RuntimeError('远程规范 Git 操作失败：' + result.stderr.decode(errors='replace').strip())
    return result.stdout


def cache_directory():
    base = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache').expanduser()
    if not base.is_absolute():
        raise RuntimeError('XDG_CACHE_HOME 必须为绝对路径')
    return base / 'qubit/rust-style-standard'


@contextlib.contextmanager
def _locked(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.lock').open('a') as lock:
        deadline = time.monotonic() + 60
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('等待远程规范缓存锁超时')
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _files(directory):
    result = {}
    for path in sorted(directory.rglob('*')):
        if path.is_symlink():
            raise ValueError('缓存包含符号链接')
        if path.is_file():
            result[path.relative_to(directory).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif not path.is_dir():
            raise ValueError('缓存包含非普通文件')
    return result


def _complete(directory):
    if not all((directory / name).is_file() for name in REQUIRED):
        return False
    # The upstream README declares its document set, including future additions.
    for link in re.findall(r'\]\(([^)]+)\)', (directory / 'README.md').read_text()):
        url = urlsplit(link.strip('<>'))
        if url.scheme or url.netloc or not url.path.endswith('.md'):
            continue
        target = (directory / unquote(url.path)).resolve()
        if directory.resolve() not in target.parents or not target.is_file():
            return False
    return True


def snapshot_digest(directory):
    """Bind every document, not only the coding-standard index, to a review."""
    return hashlib.sha256(json.dumps(_files(Path(directory)), sort_keys=True).encode()).hexdigest()


def _valid(snapshot, commit, repository):
    try:
        if snapshot.is_symlink() or (snapshot / 'style-standard').is_symlink():
            return False
        manifest_path = snapshot / 'manifest.json'
        if manifest_path.is_symlink():
            return False
        manifest = json.loads(manifest_path.read_text())
        if not isinstance(manifest, dict):
            return False
        files = _files(snapshot / 'style-standard')
        return (manifest.get('commit') == commit and manifest.get('branch') == 'main'
                and manifest.get('repository') == repository
                and manifest.get('source') == SOURCE and manifest.get('template_source') == TEMPLATE_SOURCE
                and manifest.get('files') == files
                and _complete(snapshot / 'style-standard'))
    except (OSError, ValueError, TypeError):
        return False


def ensure_current(*, cache_root=None, repository=REPOSITORY):
    """Always query main; tests may supply a disposable Git upstream explicitly."""
    root = Path(cache_root) if cache_root is not None else cache_directory()
    # A namespace prevents mixing the official source with test or future sources.
    root = root / hashlib.sha256(repository.encode()).hexdigest()[:16]
    with _locked(root):
        try:
            lines = _git('ls-remote', '--exit-code', repository, 'refs/heads/main').decode().splitlines()
        except RuntimeError as error:
            raise RemoteUnavailable(str(error)) from error
        if len(lines) != 1:
            raise RuntimeError('远程规范 main 分支不存在或返回不唯一')
        fields = lines[0].split()
        if (len(fields) != 2 or fields[1] != 'refs/heads/main'
                or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', fields[0])):
            raise RuntimeError('远程规范 main 版本无效')
        commit = fields[0]
        # A tiny atomic index points to an immutable, completely validated snapshot.
        pointer = root / (commit + '.json')
        try:
            name = json.loads(pointer.read_text())['snapshot']
            if isinstance(name, str) and Path(name).name == name and name.startswith(commit + '-'):
                existing = root / name
                if _valid(existing, commit, repository):
                    return existing / 'style-standard'
        except (OSError, ValueError, KeyError, TypeError):
            pass
        with tempfile.TemporaryDirectory(prefix='.download-', dir=root) as temporary:
            stage = Path(temporary)
            checkout = stage / 'git'
            _git('init', '-q', checkout)
            _git('fetch', '--quiet', '--no-tags', '--depth=1', repository, commit, cwd=checkout)
            actual = _git('rev-parse', 'FETCH_HEAD', cwd=checkout).decode().strip()
            if actual != commit:
                raise RuntimeError('远程规范下载版本与 main 查询不一致')
            bundle = stage / 'bundle'
            docs = bundle / 'style-standard'
            docs.mkdir(parents=True)
            tree = _git('ls-tree', '-rz', commit, '--', SOURCE, TEMPLATE_SOURCE, cwd=checkout)
            for record in tree.split(b'\0'):
                if not record:
                    continue
                metadata, raw_name = record.split(b'\t', 1)
                mode, kind, blob = metadata.decode().split()
                path = PurePosixPath(raw_name.decode())
                relative = path.relative_to(SOURCE) if path.is_relative_to(SOURCE) else path
                if (mode not in ('100644', '100755') or kind != 'blob'
                        or relative == PurePosixPath(TEMPLATE_SOURCE)
                        or relative.is_absolute() or '..' in relative.parts):
                    raise RuntimeError('远程规范必须只包含普通文件，不能包含链接或子模块')
                target = docs.joinpath(*relative.parts)
                if target.exists():
                    raise RuntimeError(f'远程规范快照包含重复路径：{relative}')
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_git('cat-file', 'blob', blob, cwd=checkout))
            if not _complete(docs):
                raise RuntimeError('远程规范不完整，缺少必需文档；保留已有快照')
            manifest = {'repository': repository, 'branch': 'main', 'commit': commit,
                        'source': SOURCE, 'template_source': TEMPLATE_SOURCE, 'files': _files(docs)}
            (bundle / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
            if not _valid(bundle, commit, repository):
                raise RuntimeError('远程规范缓存完整性校验失败')
            # Fresh directory names also allow repairing a damaged snapshot without
            # replacing paths already pinned by another running review.
            destination = root / (commit + '-' + stage.name.removeprefix('.download-'))
            bundle.rename(destination)
            pending = stage / 'pointer.json'
            pending.write_text(json.dumps({'snapshot': destination.name}) + '\n')
            os.replace(pending, pointer)
            return destination / 'style-standard'



def development_snapshot(*, cache_root=None, repository=REPOSITORY, force_refresh=False):
    """Use a validated daily cache for development, falling back offline with status."""
    base = Path(cache_root) if cache_root is not None else cache_directory()
    root = base / hashlib.sha256(repository.encode()).hexdigest()[:16]
    index = root / 'development.json'

    def cached():
        try:
            data = json.loads(index.read_text())
            name = data['snapshot']
            commit = data['commit']
            checked_at = data['checked_at']
            if (not isinstance(name, str) or Path(name).name != name
                    or not isinstance(commit, str)
                    or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit)
                    or not name.startswith(commit + '-')
                    or not isinstance(checked_at, (int, float))):
                return None
            snapshot = root / name
            if _valid(snapshot, commit, repository):
                return snapshot / 'style-standard', checked_at
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    with _locked(root):
        previous = cached()
    now = time.time()
    if previous and not force_refresh and 0 <= now - previous[1] < 86400:
        return previous[0], 'cached', previous[1]

    try:
        directory = ensure_current(cache_root=base, repository=repository)
    except RemoteUnavailable:
        if previous and not force_refresh:
            return previous[0], 'offline', previous[1]
        raise

    manifest = json.loads((directory.parent / 'manifest.json').read_text())
    with _locked(root):
        latest = cached()
        if latest and latest[1] > now:
            return latest[0], 'cached', latest[1]
        with tempfile.NamedTemporaryFile(mode='w', dir=root, prefix='.development-',
                                         delete=False) as pending:
            try:
                json.dump({'snapshot': directory.parent.name, 'commit': manifest['commit'],
                           'checked_at': now}, pending)
                pending.close()
                os.replace(pending.name, index)
            finally:
                if os.path.exists(pending.name):
                    os.unlink(pending.name)
    return directory, 'current', now


def current_snapshot(*, refresh=False):
    """One checked snapshot per process; each new invocation/resume checks again."""
    global _snapshot
    with _process_lock:
        if refresh or _snapshot is None:
            # Drop the old pin first: a failed refresh cannot silently reuse it.
            _snapshot = None
            _snapshot = ensure_current()
        return _snapshot


class Document(os.PathLike):
    """Lazy path: importing a CLI or displaying --help must not use the network."""
    def __init__(self, name):
        self.name = name

    def __fspath__(self):
        return str(current_snapshot() / self.name)

    def __str__(self):
        return os.fspath(self)

    def __getattr__(self, name):
        return getattr(current_snapshot() / self.name, name)

    def with_name(self, name):
        return Document(name)


def main():
    parser = argparse.ArgumentParser(description='检查 GitHub main 并更新 Rust 规范缓存')
    parser.add_argument('--json', action='store_true', help='输出快照路径、来源、commit 与摘要')
    parser.add_argument('--development', action='store_true', help='日常开发使用 24 小时缓存，离线时使用已验证快照')
    parser.add_argument('--refresh', action='store_true', help='强制在线刷新日常开发缓存')
    args = parser.parse_args()
    try:
        if args.refresh and not args.development:
            parser.error('--refresh requires --development')
        if args.development:
            directory, status, checked_at = development_snapshot(force_refresh=args.refresh)
        else:
            directory, status, checked_at = current_snapshot(refresh=True), 'current', time.time()
        manifest = json.loads((directory.parent / 'manifest.json').read_text())
        if args.json:
            print(json.dumps({'directory': str(directory), 'digest': snapshot_digest(directory),
                              'status': status, 'checked_at': checked_at, **manifest}, ensure_ascii=False))
        else:
            print(directory)
            if status == 'offline':
                print(f'离线使用已验证缓存，上次检查时间：{checked_at}', file=sys.stderr)
        return 0
    except (OSError, RuntimeError, ValueError) as error:
        print(f'无法确认最新 Rust 规范：{error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

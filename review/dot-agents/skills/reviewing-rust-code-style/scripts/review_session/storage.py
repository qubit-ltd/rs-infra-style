"""Filesystem boundaries, Git snapshots, and serialized durable session storage."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile


class Invalid(Exception):
    """An input or persisted state cannot safely be used."""


def require(condition, message):
    if not condition:
        raise Invalid(message)


def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(value, ensure_ascii=True, sort_keys=True).encode()
    return hashlib.sha256(value).hexdigest()


def no_links(path):
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        require(not part.is_symlink(), f"链接路径不允许：{part}")
    return path


def outside(path, root):
    return path != root and root not in path.parents and path not in root.parents


def regular_bytes(path):
    path = no_links(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), f"不是普通文件：{path}")
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, env=env)
    require(result.returncode == 0, 'Git 检查失败：' + result.stderr.decode('utf-8', 'replace').strip())
    return result.stdout


def identity(path):
    root = no_links(path)
    actual = Path(os.fsdecode(git(root, 'rev-parse', '--show-toplevel')).strip()).resolve()
    require(root == actual, '必须提供 Git 仓库根目录')
    require(not git(root, 'rev-parse', '--show-superproject-working-tree').strip(), '子模块不能冒充独立工作树')
    common = Path(os.fsdecode(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')).strip()).resolve()
    gitdir = Path(os.fsdecode(git(root, 'rev-parse', '--absolute-git-dir')).strip()).resolve()
    head = git(root, 'rev-parse', 'HEAD').decode().strip()
    return {'repo': str(root), 'common': str(common), 'gitdir': str(gitdir), 'head': head}


def safe_relative(name):
    path = Path(name)
    require(name and not path.is_absolute() and '..' not in path.parts and name != '.', '清单路径越界')
    require('.git' not in path.parts, '清单不能包含 Git 内部文件')
    return path


def entry(repo, name, mode=None):
    rel = safe_relative(name)
    path = Path(repo) / rel
    for parent in path.parents:
        if parent == Path(repo):
            break
        if parent.is_symlink():
            return {'path': name, 'role': 'symlink-boundary', 'hash': digest(os.fsencode(os.readlink(parent))),
                    'bytes': 0, 'lines': 0, 'chars': None, 'mode': 0}
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    kind = 'text'
    chars = None
    lines = 0
    if mode == '160000':
        kind = 'submodule'
        data = git(repo, 'ls-files', '--stage', '-z', '--', name)
        data += git(repo, 'status', '--porcelain=v1', '-z', '--', name)
    elif stat.S_ISLNK(info.st_mode):
        kind, data = 'symlink', os.fsencode(os.readlink(path))
    elif not stat.S_ISREG(info.st_mode):
        kind, data = 'special', str(info.st_mode).encode()
    else:
        try:
            data = regular_bytes(path)
        except OSError as error:
            kind, data = 'unreadable', str(error).encode()
        if kind == 'text':
            try:
                text = data.decode('utf-8')
                if '\0' in text:
                    raise UnicodeError('binary NUL')
                chars = len(text)
                lines = text.count('\n') + bool(text and not text.endswith('\n'))
                kind = 'rust' if path.suffix == '.rs' else 'text'
            except UnicodeError:
                kind = 'binary'
    asset_magic = (b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'GIF87a', b'GIF89a', b'%PDF-',
                   b'PK\x03\x04', b'\x1f\x8b', b'\x7fELF', b'\x00asm', b'wOFF', b'wOF2')
    source_suffix = path.suffix.lower() in ('.rs', '.py', '.c', '.h', '.cpp', '.hpp', '.js', '.ts', '.java', '.sh')
    return {'path': name, 'role': kind, 'hash': digest(data), 'bytes': len(data),
            'binary_asset': kind == 'binary' and data.startswith(asset_magic) and not source_suffix,
            'lines': lines, 'chars': chars, 'mode': stat.S_IMODE(info.st_mode)}


def rust_scope(repo):
    modes = {}
    for record in git(repo, 'ls-files', '--stage', '-z').split(b'\0'):
        if record:
            metadata, name = record.split(b'\t', 1)
            mode, _, stage = metadata.decode().split()
            require(stage == '0', '存在未合并索引，先解决冲突')
            modes[os.fsdecode(name)] = mode
    names = set(modes)
    names.update(os.fsdecode(x) for x in git(repo, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0') if x)
    result = {}
    excluded = {}
    for name in sorted(names):
        path = Path(name)
        if path.suffix != '.rs':
            continue
        boundary = next((part for part in path.parts[:-1] if part in ('generated', 'vendor')), None)
        if boundary:
            excluded[name] = f'{boundary} 目录中的非项目维护 Rust 文件'
            continue
        item = entry(repo, name, modes.get(name))
        if item is not None:
            result[name] = item
    return result, excluded


def manifest(repo):
    return rust_scope(repo)[0]


def preflight(repo):
    ident = identity(repo)
    status = git(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignore-submodules=none')
    index = git(repo, 'diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv')
    unstaged = git(repo, 'diff', '--binary', '--no-ext-diff', '--no-textconv')
    untracked = [os.fsdecode(x) for x in git(repo, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0') if x]
    untracked_snapshot = {name: entry(repo, name) for name in untracked}
    files = manifest(repo)
    return {**ident, 'dirty': bool(status),
            'dirty_fingerprint': digest([ident['head'], status.hex(), index.hex(), unstaged.hex(), untracked_snapshot, files]),
            'changes': [os.fsdecode(x) for x in status.split(b'\0') if x]}


def rules(path, companions=()):
    data = regular_bytes(path)
    text = data.decode('utf-8')
    found = {}
    in_table = False
    for line in text.splitlines():
        if not line.strip().startswith('|'):
            if in_table and found:
                break
            continue
        cols = [x.strip() for x in line.strip().strip('|').split('|')]
        if cols[0].lower() in ('id', '编号', '规则id', 'rule id'):
            in_table = True
            continue
        if not in_table or re.fullmatch(r'[:\- ]+', cols[0] or ' '):
            continue
        name = cols[0].strip('`')
        require(bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', name)), '无效规则 ID')
        require(name not in found, f'重复规则 ID：{name}')
        require(len(cols) > 1 and any(cols[1:]), f'空规则：{name}')
        found[name] = cols[1:]
    require(found, '规则索引为空或缺少 ID/编号表头')
    fingerprint = digest(data)
    if companions:
        fingerprint = digest([(str(path), fingerprint)] +
                             [(str(other), digest(regular_bytes(other))) for other in companions])
    return list(found), fingerprint


def atomic_write(path, data):
    path = no_links(path)
    if path.exists():
        require(path.is_file() and path.stat().st_nlink == 1, f'输出不是独立普通文件：{path}')
    fd, tmp = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save(directory, state):
    state['integrity'] = digest({k: v for k, v in state.items() if k != 'integrity'})
    atomic_write(directory / 'state.json', json.dumps(state, ensure_ascii=True, indent=2).encode())


def load(directory):
    require((directory / 'state.json').lstat().st_nlink == 1, '状态文件不能存在硬链接别名')
    state = json.loads(regular_bytes(directory / 'state.json'))
    require(isinstance(state, dict) and state.get('version') == 2, '旧会话范围已失效；请按新 Rust 源码清单重新初始化')
    require(state.get('integrity') == digest({k: v for k, v in state.items() if k != 'integrity'}), '状态校验失败；禁止手工修改状态')
    for name in ('repo', 'source', 'head', 'common', 'rules_path', 'rules_sources', 'rules_digest', 'rules', 'files', 'excluded_scope', 'events', 'validations', 'repository_rules'):
        require(name in state, f'状态缺失：{name}')
    require(str(directory) == state.get('session'), '会话路径与状态不匹配')
    check_roots(state['repo'], state['source'], directory, state)
    owners = set()
    for name, item in state['files'].items():
        safe_relative(name)
        require(item['meta']['path'] == name and item['state'] in ('pending', 'active', 'completed', 'blocked', 'excluded'), '文件状态损坏')
        owner = item['owner']
        require((owner is not None) == (item['state'] == 'active'), 'owner 状态不一致')
        if owner is not None:
            require(owner not in owners, 'worker 同时拥有多个文件')
            owners.add(owner)
    return state


def check_roots(repo, source, directory, state=None):
    current, original = identity(repo), identity(source)
    require(outside(Path(repo), Path(source)), '审查与原始仓库必须独立且不重叠')
    require(outside(directory, Path(repo)) and outside(directory, Path(source)), '会话必须在两个仓库之外')
    require(current['common'] == original['common'], '不是同一 Git common dir')
    require(current['gitdir'] != current['common'] and (Path(repo) / '.git').is_file(), '审查仓库必须是真正 linked worktree')
    registered = git(repo, 'worktree', 'list', '--porcelain', '-z').split(b'\0')
    require(os.fsencode('worktree ' + str(repo)) in registered, '审查目录未注册为 worktree')
    require(current['head'] == original['head'], '两个仓库 HEAD 不一致')
    if state:
        require(current['head'] == state['head'] and current['common'] == state['common'], '仓库身份或 HEAD 已改变')
    return current


@contextlib.contextmanager
def locked(directory, create=False):
    require(Path(directory).is_absolute(), '--session 必须是绝对路径')
    directory = no_links(directory)
    if create:
        directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    require(directory.is_dir(), '会话目录不存在')
    try:
        import fcntl
    except ImportError as error:
        raise Invalid('当前平台缺少 fcntl；不能提供跨进程锁') from error
    fd = os.open(directory / '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, '无效会话锁文件')
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(fd)

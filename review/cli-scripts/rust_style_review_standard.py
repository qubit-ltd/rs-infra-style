"""Share the skill's remote cache code; never resolve a local standards checkout."""
import importlib.util
import json
import hashlib
from pathlib import Path
import sys
import tempfile

_name = 'rust_style_standard'
if _name not in sys.modules:
    _loader = Path(__file__).resolve().parents[1] / (
        'dot-agents/skills/reviewing-rust-code-style/scripts/rust_style_standard.py')
    _spec = importlib.util.spec_from_file_location(_name, _loader)
    if _spec is None or _spec.loader is None:
        raise RuntimeError('缺少 Rust 远程规范缓存读取器')
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[_name] = _module
    _spec.loader.exec_module(_module)

standard = sys.modules[_name]
_run_snapshot = None


def _directory():
    return _run_snapshot or standard.current_snapshot()


class _RunDocument(standard.Document):
    def __fspath__(self):
        return str(_directory() / self.name)

    def __getattr__(self, name):
        return getattr(_directory() / self.name, name)

    def with_name(self, name):
        return _RunDocument(name)


RULES = _RunDocument('rust-coding-standard.md')
HEADER = _RunDocument('rust-file-header.md')


def _snapshot_info(runtime):
    root = Path(runtime) / 'standards-snapshot'
    directory = root / 'style-standard'
    if root.is_symlink() or directory.is_symlink() or (root / 'manifest.json').is_symlink():
        raise ValueError('运行规范快照不能是符号链接')
    metadata = json.loads((root / 'manifest.json').read_text())
    actual = standard._files(directory)
    content_digest = standard.snapshot_digest(directory)
    required = {'rust-coding-standard.md', 'rust-file-header.md'}
    if (not required.issubset(actual) or actual != metadata['files']
            or content_digest != metadata['content_digest']):
        raise ValueError('运行规范快照内容已变化；保留进度，拒绝自动升级规范')
    logical = metadata['digest']
    if logical != content_digest and logical != actual.get('rust-coding-standard.md'):
        raise ValueError('运行规范快照摘要无效')
    return directory, metadata


def save_snapshot(runtime, *, documents=None, provenance_record=None, logical_digest=None):
    """Publish a private immutable authority snapshot before reviewing a run."""
    runtime = Path(runtime)
    destination = runtime / 'standards-snapshot'
    if destination.exists() or destination.is_symlink():
        return _snapshot_info(runtime)[0]
    documents = ({str(name): path.read_bytes() for name, path in sources().items()}
                 if documents is None else documents)
    metadata = dict(provenance() if provenance_record is None else provenance_record)
    with tempfile.TemporaryDirectory(prefix='.standards-', dir=runtime) as temporary:
        bundle = Path(temporary) / 'bundle'
        directory = bundle / 'style-standard'
        directory.mkdir(parents=True)
        for name, data in documents.items():
            relative = Path(name)
            if relative.is_absolute() or any(part in ('.', '..', '.git') for part in relative.parts):
                raise ValueError(f'运行规范文档路径无效：{name}')
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        metadata['files'] = standard._files(directory)
        metadata['content_digest'] = standard.snapshot_digest(directory)
        metadata['digest'] = logical_digest or metadata['content_digest']
        (bundle / 'manifest.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + '\n')
        bundle.rename(destination)
    return _snapshot_info(runtime)[0]


def _recover_snapshot(runtime, session):
    """Adopt only bytes matching the recorded authority; never silently use main."""
    expected = session.get('rules_digest')
    candidates = [Path(worker['tree']) / '.codex/rust-style-rules' for worker in session.get('workers', [])]
    cached = getattr(standard, '_snapshot', None)
    if cached is not None:
        candidates.append(cached)
    candidates.extend(standard.cache_directory().glob('*/*/style-standard'))
    for directory in candidates:
        if not directory.is_dir() or directory.is_symlink():
            continue
        files = standard._files(directory)
        full = standard.snapshot_digest(directory)
        if expected not in (full, files.get('rust-coding-standard.md')):
            continue
        legacy = expected != full
        record = session.get('rules_source') if not legacy else None
        if not record:
            record = {'repository': 'legacy-installed-review-inputs', 'branch': 'snapshot',
                      'commit': expected, 'source': 'original task rules', 'legacy': legacy}
        return save_snapshot(runtime, documents={name: (directory / name).read_bytes() for name in files},
                             provenance_record=record, logical_digest=expected)
    raise ValueError('找不到与原任务摘要匹配的规范快照；原进度保留，不自动升级或清空完成记录')


def prepare(runtime=None, *, session=None, announce=True):
    global _run_snapshot
    if runtime is not None:
        runtime = Path(runtime)
        if not (runtime / 'standards-snapshot').exists():
            if session is None and (runtime / 'session-v3.json').is_file():
                session = json.loads((runtime / 'session-v3.json').read_text())
            if session is not None:
                _recover_snapshot(runtime, session)
            else:
                _run_snapshot = None
                standard.current_snapshot(refresh=True)
                save_snapshot(runtime)
        _run_snapshot, metadata = _snapshot_info(runtime)
        if announce:
            print(f'Rust 规范：沿用原任务快照 {metadata["digest"]}\n  缓存：{_run_snapshot}', flush=True)
        return _run_snapshot
    _run_snapshot = None
    directory = standard.current_snapshot(refresh=True)
    metadata = json.loads((directory.parent / 'manifest.json').read_text())
    print(f'Rust 规范：{metadata["repository"]} main@{metadata["commit"]}\n'
          f'  缓存：{directory}', flush=True)
    return directory


def sources():
    directory = _directory()
    return {path.relative_to(directory): path for path in sorted(directory.rglob('*')) if path.is_file()}


def digest():
    if _run_snapshot is not None:
        return _snapshot_info(_run_snapshot.parent.parent)[1]['digest']
    return standard.snapshot_digest(_directory())


def provenance():
    directory = _directory()
    metadata = json.loads((directory.parent / 'manifest.json').read_text())
    return {key: metadata[key] for key in ('repository', 'branch', 'commit', 'source', 'legacy', 'origin')
            if key in metadata} | {'digest': digest()}


def restore_inputs(runtime, tree):
    directory, metadata = _snapshot_info(runtime)
    for name in metadata['files']:
        target = Path(tree) / '.codex/rust-style-rules' / name
        if target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                      if parent != Path(tree) and Path(tree) in parent.parents):
            raise ValueError(f'规范输入路径被符号链接占用：{target}')
        data = (directory / name).read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or target.read_bytes() != data:
            target.write_bytes(data)

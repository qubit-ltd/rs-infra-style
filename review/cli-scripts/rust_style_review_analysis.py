"""Read-only deterministic analysis with independently preserved machine evidence.

The analyzer's zero exit code proves only its mechanical checks completed. All
semantic coverage records remain available to the normal LLM review pipeline.
Missing-launcher preparation runs the project's updater before worker snapshots.
Analysis itself never builds, downloads, formats, or repairs project source.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from rust_style_review_contract import COPYRIGHT_CONFIGS
from rust_style_review_merge import safe_path
import rust_style_review_standard as standard_source

SCHEMA_VERSION = 1
ADAPTER_VERSION = 5
STATUSES = {'pass', 'fail', 'needs_semantic_review', 'not_applicable', 'blocked'}


class AnalysisError(RuntimeError):
    """An analyzer or its evidence cannot safely be accepted."""


def validate_role_contract(report):
    """Reject proved role contradictions; never turn an analyzer error into PASS."""
    conflicts = []
    for item in report.get('diagnostics', []):
        if item.get('severity') != 'error':
            continue
        path = item['path']
        if (item['rule_id'] == 'TEST-003' and item['check_id'] == 'test-file-name'
                and not path.startswith(('tests/', 'src/tests/'))):
            conflicts.append(path)
        if (item['rule_id'] == 'DOC-002' and item['check_id'] == 'rustdoc-presence'
                and path.startswith(('tests/', 'src/tests/', 'benches/', 'examples/', 'fuzz/'))):
            conflicts.append(path)
    if conflicts:
        raise AnalysisError('Analyzer 与固定规范的规则适用范围冲突：' + ', '.join(sorted(set(conflicts)))
                            + '；请更新项目固定的 rs-infra-style 及已安装 Analyzer 后 resume；'
                              '保留原始诊断，停止向 worker 派发这些矛盾证据')


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _json_digest(value):
    return _digest(json.dumps(value, sort_keys=True, ensure_ascii=False).encode())


def _relative(value):
    try:
        return safe_path(value)
    except ValueError as error:
        raise AnalysisError(str(error)) from error


def _regular(tree, relative, *, required=True):
    """Validate every component before reading a repository input."""
    path = tree / _relative(relative)
    for component in (path, *path.parents):
        if component == tree:
            break
        if component.is_symlink():
            raise AnalysisError(f'确定性检查输入不能是符号链接：{relative}')
    if path.exists() and not path.is_file():
        raise AnalysisError(f'确定性检查输入不是普通文件：{relative}')
    if required and not path.is_file():
        raise AnalysisError(f'确定性检查输入缺失：{relative}')
    return path


def _launcher(tree, environment):
    configured = environment.get('RUST_STYLE_ANALYZE_SCRIPT')
    path = Path(configured) if configured else tree / '.infra/bin/style-analyze.sh'
    if not path.is_absolute():
        raise AnalysisError('Analyzer 项目入口必须使用绝对路径')
    if (path.name != 'style-analyze.sh' or path.parent.name != 'bin'
            or path.parent.parent.name != '.infra'):
        raise AnalysisError('Analyzer 入口必须是项目的 .infra/bin/style-analyze.sh')
    root = path.parents[2]
    path = _regular(root, '.infra/bin/style-analyze.sh')
    if not os.access(path, os.X_OK):
        raise AnalysisError(f'Analyzer 项目入口不可执行：{path}；请运行 update-infra.sh')
    return path


def _tool_identity(tree, environment):
    launcher = _launcher(tree, environment)
    helper = _regular(launcher.parents[2], '.infra/lib/style_analyze.py')
    launcher_digest = _digest(launcher.read_bytes())
    helper_digest = _digest(helper.read_bytes())
    try:
        outcome = subprocess.run([str(launcher), '--describe-analyzer'], capture_output=True,
                                 env=environment, cwd=tree, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AnalysisError(f'无法读取项目 Analyzer 安装信息：{launcher}；{error}') from error
    if outcome.returncode:
        raise AnalysisError(f'项目 Analyzer 安装信息检查失败（退出码 {outcome.returncode}）：'
                            f'{outcome.stderr.decode(errors="replace").strip()}；请运行 update-infra.sh')
    try:
        description = json.loads(outcome.stdout)
        if not isinstance(description, dict) or type(description.get('schema_version')) is not int or description['schema_version'] != 1:
            raise ValueError('不兼容的安装信息 schema_version')
        binary = Path(description['executable'])
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError('安装信息中的分析器路径无效')
        _hash(description.get('sha256'), 'installed analyzer.sha256')
        revision = description.get('revision')
        if revision is not None and (not isinstance(revision, str) or not re.fullmatch('[0-9a-f]{40}', revision)):
            raise ValueError('安装信息 revision 无效')
        binary = binary.resolve(strict=True)
        binary_digest = _digest(binary.read_bytes())
        if binary_digest != description['sha256']:
            raise ValueError('已安装分析器摘要不匹配')
        if (launcher_digest != _digest(launcher.read_bytes())
                or helper_digest != _digest(helper.read_bytes())):
            raise ValueError('读取安装信息时项目入口发生变化')
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise AnalysisError(f'项目 Analyzer 安装信息无效：{error}；请运行 update-infra.sh') from error
    return {'launcher': str(launcher), 'launcher_digest': launcher_digest,
            'helper': str(helper), 'helper_digest': helper_digest,
            'binary': str(binary), 'binary_digest': binary_digest,
            'revision': revision}


def prepare_project(tree, runtime, *, env=None):
    """Ensure the original project's launcher before isolated snapshots are made.

    Missing launchers authorize exactly one project updater invocation. Neither
    a PATH executable nor a native override can bypass the required launcher.
    Updates run only from this explicit preflight, never from worker analysis.
    """
    tree = Path(tree).resolve(strict=True)
    environment = dict(os.environ if env is None else env)
    explicit = environment.get('RUST_STYLE_ANALYZER')
    if explicit is not None:
        candidate = Path(explicit).expanduser()
        if not candidate.is_absolute():
            found = shutil.which(explicit, path=environment.get('PATH', os.defpath))
            candidate = Path(found) if found else tree / candidate
        environment['RUST_STYLE_ANALYZER'] = str(candidate.resolve())
    launcher = _regular(tree, '.infra/bin/style-analyze.sh', required=False)
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        updater = _regular(tree, 'update-infra.sh', required=False)
        if not updater.is_file() or not os.access(updater, os.X_OK):
            raise AnalysisError(f'项目缺少可执行的 .infra/bin/style-analyze.sh，且找不到可执行的 update-infra.sh：{tree}')
        logs = _artifact_root(tree, runtime) / 'preflight'
        if logs.is_symlink() or (logs.exists() and not logs.is_dir()):
            raise AnalysisError(f'基础设施更新日志目录不安全：{logs}')
        logs.mkdir(exist_ok=True)
        print(f'项目缺少 Analyzer 入口，执行基础设施更新：{updater}；日志：{logs}', flush=True)
        stdout_log = _artifact(logs, 'analyzer-update.stdout.log')
        stderr_log = _artifact(logs, 'analyzer-update.stderr.log')
        try:
            # Open before spawning so interruption retains live Cargo/update
            # diagnostics instead of an empty run directory or buffered bytes.
            with stdout_log.open('wb') as stdout, stderr_log.open('wb') as stderr:
                result = subprocess.run([str(updater)], cwd=tree, env=environment,
                                        stdout=stdout, stderr=stderr)
        except OSError as error:
            with stderr_log.open('ab') as stderr:
                stderr.write((str(error) + '\n').encode())
            raise AnalysisError(f'无法执行 update-infra.sh：{error}；日志：{logs}') from error
        if result.returncode:
            raise AnalysisError(f'update-infra.sh 失败（退出码 {result.returncode}）；日志：{logs}')
        launcher = _regular(tree, '.infra/bin/style-analyze.sh', required=False)
        if not launcher.is_file() or not os.access(launcher, os.X_OK):
            raise AnalysisError(f'update-infra.sh 成功后仍缺少可执行的 .infra/bin/style-analyze.sh；日志：{logs}')
    environment['RUST_STYLE_ANALYZE_SCRIPT'] = str(launcher)
    _tool_identity(tree, environment)
    return environment


def _owned_inputs(tree, requested=()):
    """Conservatively bind all owned files, plus ignored infrastructure config."""
    outcome = subprocess.run(['git', '-C', str(tree), 'ls-files', '-z', '--cached',
                              '--others', '--exclude-standard'], capture_output=True)
    if outcome.returncode:
        raise AnalysisError('无法枚举确定性检查输入：' + outcome.stderr.decode(errors='replace'))
    paths = {_relative(os.fsdecode(path)) for path in outcome.stdout.split(b'\0') if path}
    paths = {path for path in paths if not path.startswith(('.codex/', '.worktree/'))}
    paths.update(requested)
    paths.update(COPYRIGHT_CONFIGS)
    for directory in ('.infra/style', '.infra/tools'):
        root = tree / directory
        if root.is_symlink():
            raise AnalysisError(f'确定性检查配置不能是符号链接：{directory}')
        if root.is_dir():
            for current, directories, files in os.walk(root, followlinks=False):
                directories[:] = [name for name in directories
                                   if (Path(current) / name).relative_to(tree).as_posix()
                                   not in COPYRIGHT_CONFIGS]
                for name in directories:
                    child = Path(current) / name
                    if child.is_symlink():
                        raise AnalysisError(f'确定性检查配置不能是符号链接：{child.relative_to(tree)}')
                # Installed binaries are bound separately; no build caches enter inputs.
                directories[:] = [name for name in directories if name not in ('bin', 'target')]
                paths.update((Path(current) / name).relative_to(tree).as_posix() for name in files)
    result = {}
    for relative in sorted(paths):
        path = tree / relative
        symlink = next((parent for parent in (path, *path.parents)
                        if parent != tree and tree in parent.parents and parent.is_symlink()), None)
        if symlink is not None:
            # Bind unrelated owned links without following them. Requested sources
            # and reported contexts still pass the strict _regular check.
            result[relative] = {'symlink': symlink.relative_to(tree).as_posix(),
                                'target': os.readlink(symlink)}
        elif path.is_dir():
            # Gitlinks are directories rather than blobs. Bind their working
            # contents, including dirty files, without traversing link targets.
            result[relative] = {'directory': True}
            if relative in COPYRIGHT_CONFIGS:
                continue
            for current, directories, files in os.walk(path, followlinks=False):
                directories[:] = [name for name in directories
                                   if name not in ('.git', 'target', '.codex', '.worktree')]
                for name in directories + [name for name in files if name != '.git']:
                    child = Path(current) / name
                    key = child.relative_to(tree).as_posix()
                    if child.is_symlink():
                        result[key] = {'symlink': key, 'target': os.readlink(child)}
                    elif child.is_file():
                        result[key] = _digest(child.read_bytes())
                    elif not child.is_dir():
                        raise AnalysisError(f'确定性检查上下文不是普通文件：{key}')
        else:
            path = _regular(tree, relative, required=False)
            result[relative] = (_digest(path.read_bytes()) if path.is_file() else None)
    return result


def _artifact_root(tree, runtime):
    runtime = Path(runtime).absolute()
    for component in (runtime, *runtime.parents):
        if component.is_symlink():
            raise AnalysisError(f'确定性检查输出路径不能是符号链接：{component}')
    runtime = runtime.resolve()
    if runtime == tree or tree in runtime.parents or runtime in tree.parents:
        raise AnalysisError('确定性检查报告目录必须位于仓库之外，并且不能包含仓库')
    runtime.mkdir(parents=True, exist_ok=True)
    return runtime


def _artifact(directory, name):
    path = directory / name
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise AnalysisError(f'确定性检查证据路径不是普通文件：{path}')
    return path


def _write(path, value):
    data = json.dumps(value, ensure_ascii=False, indent=2) + '\n'
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     prefix='.analysis-', delete=False) as output:
        temporary = Path(output.name)
        output.write(data)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _hash(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise AnalysisError(f'确定性检查 {label} 不是 SHA-256 摘要')


def _text(value, label, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise AnalysisError(f'确定性检查 {label} 必须为字符串')


def _validate_fields(report, tree, paths, digest, exit_code, rule_ids):
    if not isinstance(report, dict) or type(report.get('schema_version')) is not int or report['schema_version'] != SCHEMA_VERSION:
        raise AnalysisError('不兼容的确定性检查报告 schema_version')
    _text(report.get('analyzer_version'), 'analyzer_version')
    for name in ('standards_digest', 'supported_standards_digest', 'input_digest'):
        _hash(report.get(name), name)
    if report['standards_digest'] != digest or report['supported_standards_digest'] != digest:
        raise AnalysisError('确定性分析器与本次固定规范摘要不匹配；不能采纳为门禁依据')
    for name in ('files', 'diagnostics', 'coverage', 'blocked', 'context_files', 'excluded'):
        if not isinstance(report.get(name), list):
            raise AnalysisError(f'确定性检查报告缺少数组：{name}')
    if any(not isinstance(item, str) for item in report['files']) or sorted(report['files']) != paths:
        raise AnalysisError('确定性检查报告文件清单不匹配')
    requested = set(paths)
    coverage_ids = {path: set() for path in paths}
    seen_checks = set()
    for item in report['coverage']:
        if not isinstance(item, dict) or _relative(item.get('path')) not in requested:
            raise AnalysisError('确定性检查覆盖记录包含未请求路径')
        if item.get('status') not in STATUSES or item.get('rule_id') not in rule_ids:
            raise AnalysisError('确定性检查覆盖记录的规则或状态无效')
        _text(item.get('check_id'), 'check_id')
        _text(item.get('evidence'), 'coverage.evidence')
        identity = (item['path'], item['rule_id'], item['check_id'])
        if identity in seen_checks:
            raise AnalysisError('确定性检查覆盖记录重复')
        seen_checks.add(identity)
        coverage_ids[item['path']].add(item['rule_id'])
    if any(ids != rule_ids for ids in coverage_ids.values()):
        raise AnalysisError('确定性检查报告缺少逐文件规则覆盖记录')
    for item in report['diagnostics']:
        if not isinstance(item, dict) or _relative(item.get('path')) not in requested:
            raise AnalysisError('确定性检查诊断包含未请求路径')
        if item.get('rule_id') not in rule_ids or item.get('severity') not in ('error', 'warning', 'info'):
            raise AnalysisError('确定性检查诊断的规则或严重程度无效')
        for key in ('check_id', 'message', 'evidence'):
            _text(item.get(key), 'diagnostic.' + key)
        _text(item.get('help'), 'diagnostic.help', empty=True)
        if any(type(item.get(key)) is not int or item[key] < 0 for key in ('line', 'column')):
            raise AnalysisError('确定性检查诊断位置无效')
        if not isinstance(item.get('related_locations'), list):
            raise AnalysisError('确定性检查关联位置不是数组')
        for related in item['related_locations']:
            if not isinstance(related, dict):
                raise AnalysisError('确定性检查关联位置无效')
            _regular(tree, related.get('path'))
            if type(related.get('line')) is not int or related['line'] < 0:
                raise AnalysisError('确定性检查关联行号无效')
    for item in report['blocked'] + report['excluded']:
        if not isinstance(item, dict):
            raise AnalysisError('确定性检查阻断或排除记录无效')
        # An empty path denotes a project-level failure, such as missing rustfmt.
        if item.get('path'):
            _relative(item['path'])
        _text(item.get('reason'), 'reason')
    contexts = set()
    for item in report['context_files']:
        if not isinstance(item, dict) or item.get('path') in contexts:
            raise AnalysisError('确定性检查上下文记录无效或重复')
        context = _regular(tree, item.get('path'))
        _hash(item.get('digest'), 'context.digest')
        if _digest(context.read_bytes()) != item['digest']:
            from rust_style_review_paths import exception_overlay
            overlay = exception_overlay(tree) if item['path'] == '.infra/style/exceptions.toml' else None
            if (not overlay or item['digest'] != overlay['effective_digest']
                    or report.get('exception_path_aliases') != overlay['aliases']):
                raise AnalysisError(f'确定性检查上下文摘要已变化：{item["path"]}')
        contexts.add(item['path'])
    errors = any(item['severity'] == 'error' for item in report['diagnostics'])
    blocked = bool(report['blocked']) or any(item['status'] == 'blocked' for item in report['coverage'])
    expected = 2 if blocked else 1 if errors else 0
    if exit_code != expected:
        raise AnalysisError(f'确定性检查退出码与报告不一致：{exit_code}，预期 {expected}')


def _validate(report, tree, paths, digest, exit_code, rule_ids):
    try:
        _validate_fields(report, tree, paths, digest, exit_code, rule_ids)
        validate_role_contract(report)
    except (TypeError, KeyError, AttributeError) as error:
        raise AnalysisError('确定性检查报告包含无效字段类型') from error


def analyze(tree, paths, runtime, *, env=None):
    """Run/cache one complete machine scan, returning independently typed evidence.

    ``paths`` is the scheduler's exact owned Rust file list. Exit 2 reports are
    returned with their blockers preserved; unavailable binaries and malformed
    evidence raise ``AnalysisError``. A clean report never skips semantic review.
    """
    tree = Path(tree)
    if tree.is_symlink():
        raise AnalysisError('确定性检查项目不能是符号链接')
    tree = tree.resolve(strict=True)
    paths = sorted({_relative(path) for path in paths})
    for path in paths:
        if not path.endswith('.rs'):
            raise AnalysisError(f'确定性检查清单只能包含 Rust 源码：{path}')
        _regular(tree, path)
    runtime = _artifact_root(tree, runtime)
    environment = dict(os.environ if env is None else env)
    installation = _tool_identity(tree, environment)
    rules = Path(os.fspath(standard_source.RULES)).parent.resolve(strict=True)
    digest = standard_source.standard.snapshot_digest(rules)
    rule_ids = set(re.findall(r'^\| ([A-Z]+-\d+) \|', (rules / 'rust-coding-standard.md').read_text(), re.M))
    if not rule_ids:
        raise AnalysisError('固定规范中没有规则索引')
    inputs = _owned_inputs(tree, paths)
    from rust_style_review_paths import exception_overlay
    overlay = exception_overlay(tree)
    identity = {'adapter_version': ADAPTER_VERSION, 'project': str(tree), 'files': paths,
                'inputs': inputs, 'installation': installation,
                'exception_aliases': overlay['aliases'] if overlay else {},
                'effective_exceptions_digest': overlay['effective_digest'] if overlay else None,
                'standards_digest': digest, 'environment_digest': _json_digest(environment)}
    key = _json_digest(identity)
    directory = runtime / key
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise AnalysisError(f'确定性检查证据目录不安全：{directory}')
    directory.mkdir(exist_ok=True)
    report_path = _artifact(directory, 'report.json')
    cache_path = _artifact(directory, 'cache.json')
    if cache_path.is_file() and report_path.is_file():
        try:
            cached = json.loads(cache_path.read_text())
            report = json.loads(report_path.read_text())
            if (cached.get('identity') == identity
                    and cached.get('report_digest') == _digest(report_path.read_bytes())):
                _validate(report, tree, paths, digest, cached['exit_code'], rule_ids)
                if _tool_identity(tree, environment) != installation:
                    raise AnalysisError('确定性检查期间 Analyzer 安装发生变化')
                return dict(report, exit_code=cached['exit_code'], cached=True,
                            report_path=str(report_path), cache_key=key)
        except (ValueError, KeyError, AnalysisError):
            # Re-run stale or damaged cache evidence; fresh evidence must validate.
            pass
    manifest = _artifact(directory, 'rust-source-list.json')
    _write(manifest, paths)
    _write(_artifact(directory, 'inputs.json'), identity)
    analysis_tree = tree
    if overlay:
        import difflib
        patch = ''.join(difflib.unified_diff(
            overlay['original'].decode().splitlines(keepends=True),
            overlay['effective'].decode().splitlines(keepends=True),
            fromfile='a/' + overlay['path'], tofile='b/' + overlay['path']))
        _artifact(directory, 'exceptions-paths.patch').write_text(patch)
        analysis_tree = directory / 'project'
        if analysis_tree.exists():
            shutil.rmtree(analysis_tree)
        analysis_tree.mkdir()
        for relative, record in inputs.items():
            if relative in COPYRIGHT_CONFIGS and isinstance(record, dict):
                # Keep an invalid policy input visible to the Analyzer without
                # copying the contents of a directory or following a symlink.
                target = analysis_tree / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if 'symlink' in record:
                    target.symlink_to(target.name)
                else:
                    target.mkdir()
                continue
            if record is None or (isinstance(record, dict) and ('symlink' in record or 'directory' in record)):
                continue
            source = _regular(tree, relative, required=False)
            if source.is_file():
                target = analysis_tree / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        (analysis_tree / overlay['path']).write_bytes(overlay['effective'])
    command = [installation['launcher'], '--project', str(analysis_tree), '--files-from', str(manifest),
               '--format', 'json', '--standards', str(rules)]
    try:
        outcome = subprocess.run(command, capture_output=True, env=environment, cwd=tree, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AnalysisError(f'确定性分析器调用失败；现场：{directory}；{error}') from error
    _artifact(directory, 'stdout.log').write_bytes(outcome.stdout)
    _artifact(directory, 'stderr.log').write_bytes(outcome.stderr)
    if outcome.returncode not in (0, 1, 2):
        raise AnalysisError(f'确定性分析器退出码异常：{outcome.returncode}；日志：{directory}')
    try:
        report = json.loads(outcome.stdout)
    except (ValueError, UnicodeError) as error:
        raise AnalysisError(f'确定性分析器返回无效 JSON；日志：{directory}') from error
    _validate(report, analysis_tree, paths, digest, outcome.returncode, rule_ids)
    if overlay:
        report['exception_path_aliases'] = dict(overlay['aliases'])
        report['exception_config_patch'] = str(directory / 'exceptions-paths.patch')
        report['effective_exceptions_digest'] = overlay['effective_digest']
        report['analysis_project'] = str(analysis_tree)
        # Preserve native context digests; cache validation re-derives aliases
        # against current source bytes instead of rewriting analyzer evidence.
        _write(_artifact(directory, 'effective-report.json'), report)
    if (_owned_inputs(tree, paths) != inputs
            or _tool_identity(tree, environment) != installation
            or standard_source.standard.snapshot_digest(rules) != digest):
        raise AnalysisError(f'确定性检查期间输入发生变化，不能采纳结果；现场：{directory}')
    _write(report_path, report)
    _write(cache_path, {'identity': identity, 'exit_code': outcome.returncode,
                        'report_digest': _digest(report_path.read_bytes())})
    return dict(report, exit_code=outcome.returncode, cached=False,
                report_path=str(report_path), cache_key=key)


def repair_findings(report, path):
    """Translate proved mechanical violations into existing agent findings."""
    return [{'id': item['rule_id'], 'path': item['path'],
             'evidence': f'[{item["check_id"]}] {item["path"]}:{item["line"]}:{item["column"]} '
                         f'{item["message"]}；{item["evidence"]}；修复方向：{item["help"]}'}
            for item in report['diagnostics'] if item['path'] == path and item['severity'] == 'error']


def prioritize(paths, report):
    """Prioritize mechanical hits while retaining every semantic-review task."""
    hits = {item['path'] for item in report['diagnostics'] if item['severity'] == 'error'}
    return sorted(paths, key=lambda path: path not in hits)

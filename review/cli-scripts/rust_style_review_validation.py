"""Build and execute scheduler-owned validation, independently of agent history."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import re
import subprocess
import shutil
import tempfile
import threading
import tomllib

PROTOCOL_VERSION = 2
PREPARATION_LOCK = threading.Lock()
FAILED_PREPARATIONS: set[Path] = set()


def manifest_for(tree: Path, path: str) -> str:
    directory = (tree / path).parent
    for parent in (directory, *directory.parents):
        if parent != tree and tree not in parent.parents:
            break
        if (parent / 'Cargo.toml').is_file():
            return (parent / 'Cargo.toml').relative_to(tree).as_posix()
    raise RuntimeError(f'找不到 Cargo.toml：{path}')


def infra_root(tree: Path, manifest: str) -> Path:
    for parent in ((tree / manifest).parent, *(tree / manifest).parent.parents):
        if parent != tree and tree not in parent.parents:
            break
        if (parent / '.infra/bin/align-ci.sh').is_file():
            return parent
    return (tree / manifest).parent


def toolchains(tree: Path, manifest: str) -> dict:
    path = infra_root(tree, manifest) / '.infra/tools/defaults.toml'
    return tomllib.loads(path.read_text()) if path.is_file() else {}


def rustfmt_command(tree: Path, path: str) -> list[str]:
    manifest = manifest_for(tree, path)
    data = tomllib.loads((tree / manifest).read_text())
    edition = data.get('package', {}).get('edition', '2015')
    if isinstance(edition, dict):
        crate_root = (tree / manifest).parent
        for parent in (crate_root, *crate_root.parents):
            if parent != tree and tree not in parent.parents:
                break
            candidate = parent / 'Cargo.toml'
            if candidate.is_file():
                workspace = tomllib.loads(candidate.read_text()).get('workspace', {})
                if 'edition' in workspace.get('package', {}):
                    edition = workspace['package']['edition']
                    break
        if not isinstance(edition, str):
            raise RuntimeError(f'无法解析 workspace edition：{manifest}')
    command = ['rustfmt']
    config = infra_root(tree, manifest) / '.infra/style/rustfmt.toml'
    if config.is_file():
        channel = toolchains(tree, manifest).get('nightly_toolchain', 'nightly')
        command.extend([f'+{channel}', '--config-path', str(config.relative_to(tree))])
    command.extend(['--check', '--edition', str(edition), '--config', 'skip_children=true', path])
    return command


def diagnostic_signature(output: str, tree: Path) -> tuple[str, ...]:
    """Prefer Cargo JSON; retain text locations when wrappers emit human diagnostics."""
    found = []
    output = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', output).replace(str(tree), '<tree>')
    for line in output.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict) and record.get('reason') == 'compiler-message':
            message = record['message']
            if message.get('level') not in ('error', 'warning'):
                continue
            found.append(json.dumps({
                'code': (message.get('code') or {}).get('code'), 'message': message.get('message'),
                'spans': [(span['file_name'], span.get('line_start'), span.get('column_start'))
                          for span in message.get('spans', []) if span.get('is_primary')]},
                sort_keys=True))
        elif re.match(r'\s*(?:error(?:\[|:)|warning:|-->|:::|Diff in )', line):
            found.append(line.strip())
    return tuple(sorted(found)) or (output.strip(),)


def classify_failure(output: str) -> str:
    lowered = output.lower()
    if 'rs-infra-tools: failed: main branch returned no revision' in lowered:
        return 'environment'
    if any(word in lowered for word in ('because --locked was passed',
            'lock file needs to be updated', 'failed to select a version',
            'failed to resolve', 'perhaps two different versions of crate',
            'multiple different versions of crate')):
        return 'dependency'
    if any(word in lowered for word in ('could not resolve host', 'failed to download',
            'failed to get successful http response', 'timeout was reached')):
        return 'environment'
    return 'source'


def only_lint_errors(output: str) -> bool:
    """Require structured lint evidence; unknown/compiler errors remain blocking."""
    errors = 0
    for line in output.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            if re.match(r'\s*error(?:\[|:)', line) and not re.match(
                    r'^error: could not compile .+ due to \d+ previous errors?$', line):
                return False
            continue
        if not isinstance(record, dict) or record.get('reason') != 'compiler-message':
            continue
        message = record.get('message', {})
        if message.get('level') != 'error':
            continue
        code = (message.get('code') or {}).get('code')
        if not isinstance(code, str) or not re.fullmatch(r'(?:clippy::)?[a-z][a-z0-9_]*', code):
            return False
        errors += 1
    return errors > 0


def failure_causes(output: str) -> list[str]:
    conflicts = []
    errors = []
    for line in output.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            if re.match(r'\s*error(?:\[|:)', line):
                errors.append(line.strip())
            if 'versions of crate' in line:
                conflicts.append(line.strip())
            continue
        if not isinstance(record, dict) or record.get('reason') != 'compiler-message':
            continue
        message = record.get('message', {})
        if message.get('level') != 'error':
            continue
        for child in message.get('children', []):
            text = child.get('message', '')
            if 'versions of crate' in text:
                conflicts.append(text)
        code = (message.get('code') or {}).get('code') or 'error'
        errors.append(f'{code}: {message.get("message", "")}'[:300])
    return list(dict.fromkeys(conflicts or errors))[:4]


def execute_once(tree: Path, item: dict, log_path: Path, env: dict | None) -> dict:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = item['command']
    with log_path.open('wb') as output:
        try:
            result = subprocess.run(command, cwd=tree, env=env, stdout=output,
                                    stderr=subprocess.STDOUT)
            code = result.returncode
        except OSError as error:
            output.write(f'无法启动验证命令：{error}\n'.encode())
            code = 127
    text = log_path.read_text(errors='replace')
    return {**item, 'exit_code': code, 'log': str(log_path),
            'failure_kind': ('environment' if code == 127 else classify_failure(text)) if code else None,
            'diagnostics': list(diagnostic_signature(text, tree)) if code else [],
            'causes': failure_causes(text) if code else []}


def lockfile_required(output: str) -> bool:
    return any(message in output.lower() for message in
               ('because --locked was passed', 'lock file needs to be updated'))


def local_dependency_inputs(repo: Path) -> dict[str, dict[str, str]]:
    """Follow explicit path edges, including transitive local dependency manifests."""
    result = {}
    pending = [repo.resolve()]

    def paths(value):
        if isinstance(value, dict):
            if isinstance(value.get('path'), str):
                yield value['path']
            for nested in value.values():
                yield from paths(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from paths(nested)

    while pending:
        root = pending.pop().resolve()
        if str(root) in result:
            continue
        result[str(root)] = dependency_state(root)
        for manifest in discover_manifests(root):
            try:
                document = tomllib.loads((root / manifest).read_text())
            except tomllib.TOMLDecodeError:
                # Use Cargo's parser for syntax newer than Python's TOML parser.
                outcome = subprocess.run(['cargo', 'read-manifest', '--offline',
                    '--manifest-path', str(root / manifest)], cwd=root,
                    capture_output=True, text=True)
                if outcome.returncode:
                    raise RuntimeError(f'无法读取本地依赖 manifest：{root / manifest}: '
                                       f'{outcome.stderr.strip()}')
                document = json.loads(outcome.stdout).get('dependencies', [])
            for relative in paths(document):
                target = (root / Path(manifest).parent / relative).resolve()
                if (target / 'Cargo.toml').is_file() and target != root and root not in target.parents:
                    pending.append(target)
    result.pop(str(repo.resolve()), None)
    return result


def configure_dependency_source(repo: Path, env: dict[str, str]) -> None:
    """Pin the caller's current dependency inputs, including uncommitted fixes."""
    repo = repo.resolve()
    current = json.dumps(dependency_state(repo), sort_keys=True)
    local_inputs = json.dumps(local_dependency_inputs(repo), sort_keys=True)
    if '_RUST_REVIEW_DEPENDENCY_INPUTS' in env:
        if env.get('_RUST_REVIEW_DEPENDENCY_REPO') != str(repo) or env[
                '_RUST_REVIEW_DEPENDENCY_INPUTS'] != current:
            raise RuntimeError('原仓库依赖输入在验证期间发生变化，请重新启动本次运行')
        if env.get('_RUST_REVIEW_LOCAL_DEPENDENCIES') != local_inputs:
            raise RuntimeError('本地依赖输入在验证期间发生变化，请重新启动本次运行')
        return
    env['_RUST_REVIEW_LOCAL_DEPENDENCIES'] = local_inputs
    env['_RUST_REVIEW_DEPENDENCY_REPO'] = str(repo)
    env['_RUST_REVIEW_DEPENDENCY_INPUTS'] = current


def execute(tree: Path, item: dict, log_path: Path, env: dict | None) -> dict:
    source = (env or {}).get('_RUST_REVIEW_DEPENDENCY_REPO')
    if source is None or item['command'][0] != 'cargo':
        return execute_with_lockfiles(tree, item, log_path, env)
    repo = Path(source)
    configure_dependency_source(repo, env)
    expected = json.loads(env['_RUST_REVIEW_DEPENDENCY_INPUTS'])
    with tempfile.TemporaryDirectory(prefix='.rust-validation.', dir=repo.parent) as temporary:
        shadow = Path(temporary)
        shutil.copytree(tree, shadow, symlinks=True, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('.git', 'target', '.codex', 'node_modules'))
        for relative in dependency_state(shadow).keys() - expected.keys():
            (shadow / relative).unlink()
        for relative in expected:
            target = shadow / relative
            if target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                                          if parent != shadow and shadow in parent.parents):
                raise RuntimeError(f'依赖输入目标不能是符号链接：{relative}')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / relative, target)
        configure_dependency_source(repo, env)
        fixed = dependency_state(shadow)
        record = execute_with_lockfiles(shadow, item, log_path, env)
        current = dependency_state(shadow)
        changed = sorted(path for path in fixed.keys() | current.keys()
                         if fixed.get(path) != current.get(path))
        if changed:
            record['dependency_changes'] = sorted(set(record.get('dependency_changes', [])) | set(changed))
            record['failure_kind'] = 'dependency'
        configure_dependency_source(repo, env)
        output = log_path.read_text(errors='replace').replace(str(shadow), str(tree))
        log_path.write_text(output)
        record['diagnostics'] = list(diagnostic_signature(output, tree)) if record['exit_code'] else []
        record['causes'] = [cause.replace(str(shadow), str(tree))
                            for cause in record.get('causes', [])]
        record['dependency_source'] = {'repo': str(repo), 'inputs': expected,
                                       'local_dependencies': json.loads(env['_RUST_REVIEW_LOCAL_DEPENDENCIES'])}
        return record


def execute_with_lockfiles(tree: Path, item: dict, log_path: Path, env: dict | None) -> dict:
    record = execute_once(tree, item, log_path, env)
    if (not record['exit_code'] or item['command'][0] != 'cargo'
            or '--locked' not in item['command']
            or not lockfile_required(log_path.read_text(errors='replace'))):
        return record
    # Resolution belongs to the scheduler, never to an agent or the source tree.
    # A fresh copy also lets nested fixture Cargo commands use the prepared locks.
    original_inputs = dependency_state(tree)
    initial_log = log_path.with_suffix('.locked.log')
    shutil.copyfile(log_path, initial_log)
    log_root = next((parent for parent in log_path.parents if parent.name == 'logs'),
                    log_path.parent)
    cache = log_root.parent / 'dependency-lockfiles'
    manifest = item['manifest']
    channel = toolchains(tree, manifest).get('build_toolchain')
    manifests = {manifest}
    if 'test' in item['command'][1:3] and '--test' in item['command']:
        test = item['command'][item['command'].index('--test') + 1]
        for candidate in discover_manifests(tree):
            for owner, arguments in fixture_test_commands(tree, candidate):
                if owner == manifest and arguments[arguments.index('--test') + 1] == test:
                    manifests.add(candidate)
    key = hashlib.sha256(json.dumps([original_inputs, sorted(manifests), channel,
                                   (env or {}).get('_RUST_REVIEW_DEPENDENCY_REPO'),
                                   (env or {}).get('_RUST_REVIEW_LOCAL_DEPENDENCIES')],
                                  sort_keys=True).encode()).hexdigest()
    snapshot = cache / key
    report_path = snapshot / 'preparation.json'
    with tempfile.TemporaryDirectory(prefix='.rust-validation.', dir=tree.parent) as temporary:
        # Keep the copy at the same depth so external ../path dependencies resolve
        # exactly as in the reviewed tree; never copy or modify those dependencies.
        shadow = Path(temporary)
        shutil.copytree(tree, shadow, symlinks=True, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('.git', 'target', '.codex',
                                                     'node_modules'))
        with PREPARATION_LOCK:
            existing = json.loads(report_path.read_text()) if report_path.is_file() else None
            if existing is None or (not existing['ok'] and report_path not in FAILED_PREPARATIONS):
                snapshot.mkdir(parents=True, exist_ok=True)
                commands = []
                for index, candidate in enumerate(sorted(manifests), 1):
                    candidate_channel = toolchains(tree, candidate).get('build_toolchain')
                    command = ['cargo', *([f'+{candidate_channel}'] if candidate_channel else []),
                               'metadata', '--format-version', '1', '--all-features',
                               '--manifest-path', candidate]
                    commands.append(execute_once(shadow, {'name': 'prepare-lockfiles',
                        'manifest': candidate, 'command': command},
                        snapshot / f'metadata-{index:03d}.log', env))
                current = dependency_state(shadow)
                changed = sorted(path for path in original_inputs.keys() | current.keys()
                                 if original_inputs.get(path) != current.get(path))
                invalid = [path for path in changed
                           if Path(path).name != 'Cargo.lock' or path not in current]
                preparation = {'ok': all(not command['exit_code'] for command in commands) and not invalid,
                               'commands': commands, 'inputs': original_inputs,
                               'changed_lockfiles': changed, 'invalid_changes': invalid,
                               'locks': {path: current[path] for path in changed if path in current}}
                if preparation['ok']:
                    for path in changed:
                        target = snapshot / 'locks' / path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(shadow / path, target)
                write_report(report_path, preparation)
                if preparation['ok']:
                    print(f'依赖锁文件准备：{", ".join(changed) or "无需变更"}；'
                          f'仅用于隔离验证；记录：{report_path}', flush=True)
                else:
                    FAILED_PREPARATIONS.add(report_path)
            preparation = json.loads(report_path.read_text())
            record['lockfile_preparation'] = str(report_path)
            record['initial_log'] = str(initial_log)
            if not preparation['ok']:
                # Failed preparation is evidence, not permission to ignore a blocker.
                record['causes'] = [f'依赖准备失败 ({command["manifest"]}): {cause}'
                                    for command in preparation['commands']
                                    for cause in command.get('causes', [])] or record['causes']
                return record
            for path, digest in preparation['locks'].items():
                source = snapshot / 'locks' / path
                if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != digest:
                    raise RuntimeError(f'验证依赖快照损坏：{source}')
                target = shadow / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        fixed = dependency_state(shadow)
        retried = execute_once(shadow, item, log_path, env)
        current = dependency_state(shadow)
        changed = sorted(path for path in fixed.keys() | current.keys()
                         if fixed.get(path) != current.get(path))
        if changed:
            retried['dependency_changes'] = changed
            retried['failure_kind'] = 'dependency'
        # Diagnostics and paths should refer to the reviewed tree, not a discarded copy.
        output = log_path.read_text(errors='replace').replace(str(shadow), str(tree))
        log_path.write_text(output)
        retried['diagnostics'] = list(diagnostic_signature(output, tree)) if retried['exit_code'] else []
        retried['causes'] = failure_causes(output) if retried['exit_code'] else []
        retried['lockfile_preparation'] = str(report_path)
        retried['initial_log'] = str(initial_log)
        return retried


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


def validate_final_files(tree: Path, changes: dict, log_dir: Path,
                         env: dict | None) -> dict:
    report = {'version': PROTOCOL_VERSION, 'ok': False, 'commands': []}
    for path, change in sorted(changes.items()):
        if not path.endswith('.rs') or change['change'] in ('DELETED', 'MOVED_FROM'):
            continue
        target = tree / path
        if target.is_symlink() or not target.is_file():
            raise RuntimeError(f'最终格式检查路径不是普通文件：{path}')
        item = {'name': 'rustfmt', 'command': rustfmt_command(tree, path), 'paths': [path]}
        record = execute(tree, item, log_dir / f'rustfmt-{len(report["commands"]) + 1:04d}.log', env)
        report['commands'].append(record)
    report['ok'] = all(item['exit_code'] == 0 for item in report['commands'])
    write_report(log_dir / 'final-validation.json', report)
    if not report['ok']:
        raise RuntimeError(f'最终格式检查失败；日志：{log_dir / "final-validation.json"}')
    return report


def fixture_test_commands(tree: Path, manifest: str) -> list[tuple[str, list[str]]]:
    """Resolve a fixture to its harness; never equate fixture exit status with success."""
    parts = Path(manifest).parts
    fixture_index = next((index for index in range(len(parts) - 1)
                          if parts[index:index + 2] == ('tests', 'fixtures')), None)
    if fixture_index is None:
        return []
    config_path = tree / '.rust-style-review.json'
    config = json.loads(config_path.read_text()) if config_path.is_file() else {}
    override = config.get('fixtures', {}).get(manifest)
    if override is not None:
        if override == {'kind': 'standalone'}:
            return []
        if not isinstance(override, dict) or set(override) != {'manifest', 'test'}:
            raise RuntimeError(f'fixture 验证入口配置无效：{manifest}')
        owner = override['manifest']
        test = override['test']
        if (not isinstance(owner, str) or Path(owner).is_absolute()
                or '..' in Path(owner).parts or not owner.endswith('Cargo.toml')
                or not isinstance(test, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_-]*', test)
                or not (tree / owner).is_file()):
            raise RuntimeError(f'fixture 验证入口配置无效：{manifest}')
        return [(owner, ['test', '--locked', '--manifest-path', owner,
                         '--test', test, '--all-features'])]
    owner_dir = Path(*parts[:fixture_index])
    owner_manifest = (owner_dir / 'Cargo.toml').as_posix()
    relative_fixture = Path(*parts[fixture_index:]).as_posix()
    commands = []
    test_dir = tree / owner_dir / 'tests'
    for test in sorted(test_dir.glob('*.rs')):
        source = test.read_text()
        if f'"{relative_fixture}"' in source:
            commands.append((owner_manifest,
                             ['test', '--locked', '--manifest-path', owner_manifest,
                              '--test', test.stem, '--all-features']))
    # Directory placement alone does not establish an expected-failure contract.
    # Without an identified harness, use the ordinary locked compilation plan.
    # A real failure remains blocking; never accept it merely as "a fixture".
    return commands


def build_validation_plan(tree: Path, manifests: list[str]) -> list[dict]:
    plan = []
    seen = set()
    def add(manifest, arguments, name):
        channels = toolchains(tree, manifest)
        channel = channels.get('clippy_toolchain' if arguments[0] == 'clippy' else 'build_toolchain')
        command = ['cargo', *([f'+{channel}'] if channel else []), *arguments]
        if tuple(command) not in seen:
            plan.append({'name': f'{name}-{len(plan) + 1:03d}',
                         'manifest': manifest, 'command': command})
            seen.add(tuple(command))
    for manifest in sorted(set(manifests)):
        fixture_tests = fixture_test_commands(tree, manifest)
        if fixture_tests:
            for owner, arguments in fixture_tests:
                add(owner, arguments, 'fixture-test')
            continue
        options = ['--locked', '--workspace', '--all-targets', '--manifest-path', manifest]
        for features in ([], ['--all-features']):
            add(manifest, ['check', *options, *features, '--message-format=json'], 'cargo-check')
        add(manifest, ['clippy', *options, '--all-features', '--message-format=json',
                       '--', '-D', 'warnings'], 'clippy')
    return plan


def discover_manifests(tree: Path) -> list[str]:
    manifests = []
    for directory, children, files in os.walk(tree, followlinks=False):
        children[:] = [name for name in children if name not in
                       {'.git', 'target', '.codex', 'node_modules', 'vendor', 'generated'}
                       and not (Path(directory) / name).is_symlink()]
        if 'Cargo.toml' in files:
            manifests.append((Path(directory) / 'Cargo.toml').relative_to(tree).as_posix())
    return sorted(manifests)


def dependency_state(tree: Path) -> dict[str, str]:
    """Include ignored fixture locks: an outer --locked cannot constrain child Cargo."""
    paths = set(discover_manifests(tree))
    for manifest in tuple(paths):
        directory = Path(manifest).parent
        paths.add((directory / 'Cargo.lock').as_posix())
        for parent in (directory, *directory.parents):
            for name in ('.cargo/config', '.cargo/config.toml', 'rust-toolchain',
                         'rust-toolchain.toml', '.infra/ci/local-path-dependencies.tsv'):
                paths.add((parent / name).as_posix())
    paths.add('.rust-style-review.json')
    result = {}
    for relative in sorted(paths):
        path = tree / relative
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents
                                    if parent != tree and tree in parent.parents):
            raise RuntimeError(f'依赖输入不能是符号链接：{relative}')
        if path.is_file():
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def preflight_validation(tree: Path, plan: list[dict], log_dir: Path,
                         env: dict | None, *, phase: str = '基线',
                         allow_baseline_lints: bool = False) -> dict:
    """Run each independent stage even if an earlier stage fails; never repair baselines."""
    if not plan:
        raise RuntimeError('验证计划为空，拒绝宣称验证通过')
    report = {'version': PROTOCOL_VERSION, 'ok': False, 'commands': []}
    inputs = dependency_state(tree)
    for item in plan:
        record = execute(tree, item, log_dir / f'{item["name"]}.log', env)
        current = dependency_state(tree)
        changed = sorted(path for path in inputs.keys() | current.keys()
                         if inputs.get(path) != current.get(path))
        if changed:
            record['dependency_changes'] = changed
            record['failure_kind'] = 'dependency'
        if (allow_baseline_lints and phase == '基线' and not changed
                and record['exit_code'] != 0 and record['failure_kind'] == 'source'
                and 'clippy' in item['command'][1:3]
                and only_lint_errors(Path(record['log']).read_text(errors='replace'))):
            record['failure_kind'] = 'lint'
            record['deferred_until_final_validation'] = True
            print(f'  {item["name"]}：记录基线已有 lint，留待审查修复；最终仍须通过；'
                  f'日志：{record["log"]}', flush=True)
        report['commands'].append(record)
        write_report(log_dir / 'validation-results.json', report)
    report['ok'] = all((item['exit_code'] == 0 or item.get('deferred_until_final_validation'))
                       and not item.get('dependency_changes')
                       for item in report['commands'])
    write_report(log_dir / 'validation-results.json', report)
    if not report['ok']:
        failed = [f'{item["name"]} ({item["failure_kind"]})' for item in report['commands']
                  if (item['exit_code'] and not item.get('deferred_until_final_validation'))
                  or item.get('dependency_changes')]
        causes = list(dict.fromkeys(f'{item["manifest"]}: {cause}'
                      for item in report['commands'] for cause in item.get('causes', [])))
        details = f'原因：{"；".join(causes[:4])}；' if causes else ''
        raise RuntimeError(f'{phase}验证阻塞：{", ".join(failed)}；{details}'
                           f'请先处理验证问题。日志：{log_dir / "validation-results.json"}')
    return report

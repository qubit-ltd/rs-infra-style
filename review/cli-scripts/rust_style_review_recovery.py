"""Recover style-review progress without changing reports or worker files."""
import hashlib
import json
import re
from pathlib import Path

from rust_style_review_engine import fingerprint
from rust_style_review_context import compatible_index_change
from rust_style_review_state import rule_ids


INDEX = '.codex/rust-style-dependencies/index.json'
RULES_PREFIX = '.codex/rust-style-rules/'


def _failed(report):
    rules = report.get('rules', [])
    return (bool(report.get('org_repair') or report.get('findings') or report.get('unresolved'))
            or (isinstance(rules, list)
                and any(isinstance(rule, dict) and rule.get('status') == 'FAIL'
                        for rule in rules)))


def _reports(logs):
    """Use numeric task order in the current v3 journal, never file mtimes."""
    accepted, unaccepted, invalid = {}, {}, {}
    for artifact in logs.glob('task-*.json'):
        stem = artifact.name.removeprefix('task-').removesuffix('.json')
        is_accepted = stem.endswith('.accepted')
        number = stem.removesuffix('.accepted')
        if not number.isdigit():
            continue
        order = int(number)
        try:
            if artifact.is_symlink():
                raise ValueError('report is a symlink')
            report = json.loads(artifact.read_text())
            if not isinstance(report, dict) or not isinstance(report.get('main_file'), str):
                raise ValueError('report has no task identity')
        except (OSError, ValueError):
            # A broken response has no trustworthy task identity of its own.
            # Its immutable before journal may identify the affected path;
            # unknown identities remain audit-only rather than poisoning
            # unrelated tasks whose accepted evidence is complete.
            before = artifact.with_name(f'task-{number}.before.json')
            path = None
            try:
                if not before.is_symlink():
                    journal = json.loads(before.read_text())
                    if isinstance(journal, dict) and isinstance(journal.get('main_file'), str):
                        path = journal['main_file']
            except (OSError, ValueError):
                pass
            invalid.setdefault(path, []).append(order)
            continue
        destination = accepted if is_accepted else unaccepted
        path = report['main_file']
        if path not in destination or destination[path][0] < order:
            destination[path] = (order, artifact, report)
    return accepted, unaccepted, invalid


def _normalize(tree, expected):
    """Normalize only installed rule snapshots and compatible index metadata."""
    current = fingerprint(tree, expected)
    normalized = dict(expected)
    for path in expected:
        if path.startswith(RULES_PREFIX):
            if current[path] is None:
                return None
            normalized[path] = current[path]
        elif path == INDEX and expected[path] != current[path]:
            if not compatible_index_change(tree, expected[path], current[path], expected):
                return None
            normalized[path] = current[path]
        elif expected[path] != current[path]:
            return None
    return normalized


def _valid_inputs(inputs):
    if not isinstance(inputs, dict):
        return False
    for path, record in inputs.items():
        if (not isinstance(path, str) or not path or Path(path).is_absolute()
                or '..' in Path(path).parts):
            return False
        if record is not None and (
                not isinstance(record, dict)
                or not isinstance(record.get('digest'), str)
                or not re.fullmatch('[0-9a-f]{64}', record['digest'])
                or type(record.get('mode')) is not int):
            return False
    return True


def _change_input(record):
    """Convert a change snapshot's Git file mode to fingerprint permissions."""
    mode = record.get('mode')
    if isinstance(mode, str):
        mode = {'100644': 0o644, '100755': 0o755}.get(mode)
    return {'digest': record.get('digest'), 'mode': mode}


def _historical_integrity(artifact, report):
    """Check archived evidence against its own snapshot, never today's source."""
    inputs = report['inputs']
    read_paths = report.get('read_paths', [])
    # Fingerprints explicitly encode absent paths as None (including moved
    # source paths). Missing keys, not absent-file records, mean lost evidence.
    if (not isinstance(read_paths, list)
            or any(not isinstance(path, str) or path not in inputs for path in read_paths)):
        return 'incomplete_report_inputs'
    changes = report.get('changes', {})
    if not isinstance(changes, dict):
        return 'invalid_report_changes'
    records = list(inputs.values())
    for path, change in changes.items():
        if not isinstance(change, dict):
            return 'invalid_report_changes'
        after, before = change.get('after'), change.get('before')
        if not isinstance(after, dict) or not isinstance(before, dict):
            return 'invalid_report_changes'
        if after.get('kind') == 'file':
            recorded = inputs.get(path)
            if recorded is not None and isinstance(after.get('mode'), str):
                # Git records the executable bit, not group or other permissions.
                recorded = {**recorded, 'mode': 0o755 if recorded['mode'] & 0o111 else 0o644}
            if recorded != _change_input(after):
                return 'invalid_report_changes'
        elif after.get('kind') != 'absent' or inputs.get(path) is not None:
            return 'invalid_report_changes'
        if before.get('kind') == 'file':
            if not _valid_inputs({path: _change_input(before)}):
                return 'invalid_report_changes'
            records.append(before)
    for record in records:
        if record is None:
            continue
        snapshot = artifact.parent / 'source-snapshots' / (record['digest'] + '.bin')
        if snapshot.is_symlink() or (snapshot.exists() and (
                not snapshot.is_file()
                or hashlib.sha256(snapshot.read_bytes()).hexdigest() != record['digest'])):
            return 'invalid_source_snapshot'
    return None


def _retry_guard_error(worker, path):
    """Identify scheduler convergence guards, not agent execution failures."""
    error = worker.get('errors', {}).get(path, '')
    return isinstance(error, str) and error.startswith((
        f'风格修复无进展：{path}；', f'续审未收敛：{path}；'))


def _evidence(tree, path, worker, accepted, unaccepted, invalid, *, recheck_context,
              readonly_done=False):
    if not fingerprint(tree, [path])[path]:
        return 'missing_main', None, None
    if path not in accepted:
        return 'no_accepted_report', None, None
    order, artifact, report = accepted[path]
    readonly_done = readonly_done and report.get('mode') == 'review'
    if ((worker.get('errors', {}).get(path)
             and (recheck_context or not _retry_guard_error(worker, path)))
            or (worker.get('findings', {}).get(path) and not readonly_done)):
        return 'current_findings_or_errors', None, None
    if any(number > order for number in invalid.get(path, [])):
        return 'invalid_later_report', None, None
    if path in unaccepted:
        last_order, _, last = unaccepted[path]
        if last_order > order:
            if _failed(last):
                return 'later_unaccepted_failure', None, None
            if not recheck_context:
                return 'later_unaccepted_report', None, None
    if _failed(report) and not readonly_done:
        return 'latest_accepted_failure', None, None
    if report.get('review_protocol') not in (4, 5, 6):
        return 'unsupported_report_protocol', None, None
    rules = report.get('rules')
    if (not isinstance(rules, list) or not rules
            or any(not isinstance(rule, dict)
                   or not isinstance(rule.get('id'), str) or not rule['id']
                   or rule.get('status') not in (('PASS', 'FIXED', 'N/A', 'FAIL')
                                               if readonly_done else ('PASS', 'FIXED', 'N/A'))
                   for rule in rules)):
        return 'invalid_report_rules', None, None
    covered = {rule['id'] for rule in rules}
    if len(covered) != len(rules):
        return 'invalid_report_rules', None, None
    installed_rules = tree / RULES_PREFIX / 'rust-coding-standard.md'
    locked = rule_ids(installed_rules) if installed_rules.is_file() else set()
    if recheck_context and not locked.issubset(covered):
        return 'missing_locked_rules', None, None
    reported = report.get('inputs')
    if not isinstance(reported, dict) or not reported.get(path):
        return 'incomplete_report_inputs', None, None
    stored = worker.get('inputs', {}).get(path)
    # Existing session evidence is authoritative; a report is only a fallback
    # when no session snapshot was saved at all.
    expected = reported if stored is None else stored
    if not isinstance(expected, dict) or not expected.get(path):
        return 'incomplete_session_inputs', None, None
    if not recheck_context:
        if not _valid_inputs(reported):
            return 'invalid_report_inputs', None, None
        if not _valid_inputs(expected):
            return 'invalid_session_inputs', None, None
        reason = _historical_integrity(artifact, report)
        if reason:
            return reason, None, None
    normalized = _normalize(tree, expected) if recheck_context else dict(expected)
    proven = _normalize(tree, reported) if recheck_context else dict(reported)
    if normalized is None or proven is None:
        return 'changed_inputs', None, None
    actual = {key: value for key, value in normalized.items()
              if not key.startswith(RULES_PREFIX)}
    report_actual = {key: value for key, value in proven.items()
                     if not key.startswith(RULES_PREFIX)}
    if not recheck_context and actual.get(INDEX) != report_actual.get(INDEX):
        # Earlier strict recovery may have refreshed only the session index.
        # Both recorded indexes must still resolve to the same compatible context.
        current_index = fingerprint(tree, [INDEX])[INDEX]
        if all(record == current_index or compatible_index_change(tree, record, current_index, expected)
               for record in (actual.get(INDEX), report_actual.get(INDEX))):
            actual[INDEX] = report_actual[INDEX] = current_index
    if actual != report_actual:
        return 'session_report_input_mismatch', None, None
    provenance = {
        'rules_digest': report.get('rules_digest'),
        'rules_source': report.get('rules_source'),
        'rule_ids': sorted(covered),
        'accepted_path': str(artifact),
        'report_path': report.get('result_path', str(artifact).replace('.accepted.json', '.json')),
        'review_protocol': report['review_protocol'],
        'rules_inputs': {key: value for key, value in reported.items()
                         if key.startswith(RULES_PREFIX)},
    }
    return None, normalized, provenance


def _legacy_evidence(tree, path, worker, session, logs, unaccepted, invalid):
    """Retain imported legacy completion only with its validated report proof."""
    if not fingerprint(tree, [path])[path]:
        return 'missing_main', None, None
    if worker.get('findings', {}).get(path) or worker.get('errors', {}).get(path):
        return 'current_findings_or_errors', None, None
    if path in unaccepted or invalid.get(path):
        return 'later_unaccepted_report', None, None
    candidates = {}
    for artifact in logs.glob('session-*.json'):
        match = re.fullmatch(r'session-([0-9]+)(\.validated)?\.json', artifact.name)
        if not match:
            continue
        number = int(match[1])
        if number not in candidates or match[2]:
            candidates[number] = artifact
    latest = None
    for number in sorted(candidates):
        artifact = candidates[number]
        if artifact.is_symlink():
            return 'invalid_legacy_report', None, None
        report = json.loads(artifact.read_text())
        if not isinstance(report, dict):
            return 'invalid_legacy_report', None, None
        if report.get('main_file') == path:
            latest = artifact, report
    if latest is None or not latest[0].name.endswith('.validated.json'):
        return 'no_accepted_report', None, None
    artifact, report = latest
    previous = worker.get('review_provenance', {}).get(path)
    authority = previous if previous is not None else session
    if (not isinstance(authority, dict) or not authority.get('rules_digest')
            or not isinstance(authority.get('rules_source'), dict)
            or report.get('rules_digest') != authority['rules_digest']
            or report.get('rules_source') != authority['rules_source']):
        return 'invalid_legacy_provenance', None, None
    if previous is not None and (previous.get('review_protocol') != 'legacy'
            or previous.get('accepted_path') != str(artifact)):
        return 'invalid_legacy_provenance', None, None
    rules = report.get('rules')
    if (not isinstance(rules, list) or not rules
            or any(not isinstance(rule, dict) or not isinstance(rule.get('id'), str)
                   or not rule['id'] or rule.get('status') not in ('PASS', 'FIXED', 'N/A', 'FAIL')
                   or (rule['id'] != 'VERIFY-001' and rule['status'] == 'FAIL') for rule in rules)):
        return 'invalid_legacy_rules', None, None
    covered = sorted(rule['id'] for rule in rules)
    if len(set(covered)) != len(covered) or (previous is not None
            and previous.get('rule_ids') != covered):
        return 'invalid_legacy_rules', None, None
    for key in ('findings', 'unresolved'):
        items = report.get(key, [])
        if (not isinstance(items, list) or any(not isinstance(item, dict)
                or item.get('id') != 'VERIFY-001' for item in items)):
            return 'latest_accepted_failure', None, None
    inputs = worker.get('inputs', {}).get(path)
    read_paths = report.get('read_paths')
    if (not _valid_inputs(inputs) or not inputs.get(path)
            or not isinstance(read_paths, list) or path not in read_paths
            or any(not isinstance(read, str) or (not read.startswith('.codex/')
                       and not inputs.get(read)) for read in read_paths)):
        return 'incomplete_session_inputs', None, None
    return None, dict(inputs), {
        'rules_digest': report['rules_digest'], 'rules_source': report['rules_source'],
        'rule_ids': covered, 'accepted_path': str(artifact),
        'report_path': str(artifact), 'review_protocol': 'legacy', 'rules_inputs': {}}


def recover_reviews(session: dict, runtime: Path, *, recheck_context=True) -> dict:
    """Mutate progress only; provenance always describes the original review.

    The caller must install the explicitly selected rule snapshot first and is
    responsible for saving the resulting session. No worker files are written.
    Failed accepted evidence demotes an existing done item back to pending if
    its main file survives. With context rechecking, legacy done items without
    v3 accepted evidence stay with the caller's existing fingerprint validation,
    without normalization. Historical recovery requires accepted evidence or
    an imported completion backed by its validated legacy report.
    Unrelated historical inputs never become candidates. With recheck_context=False,
    accepted history survives later content changes without rewriting original
    input hashes or claiming coverage of a newly installed rule snapshot.
    Completed read-only evaluations retain their recorded findings; fix-mode
    findings and unfinished read-only tasks remain pending.
    """
    summaries = []
    for worker in session['workers']:
        tree = Path(worker['tree'])
        accepted, unaccepted, invalid = _reports(Path(runtime) / 'logs' / tree.name / 'v3')
        summary = {'worker': tree.name, 'restored': 0, 'remaining': 0,
                   'retained': 0, 'unverified_retained': 0,
                   'unattributed_invalid_reports': len(invalid.get(None, [])),
                   'rejected': {}, 'rejected_paths': {}}
        candidates = list(dict.fromkeys([*worker['done'], *worker['pending']]))
        for path in candidates:
            was_done = path in worker['done']
            if recheck_context and was_done and path not in accepted:
                summary['unverified_retained'] += 1
                continue
            try:
                legacy_provenance = worker.get('review_provenance', {}).get(path, {})
                if (not recheck_context and session.get('legacy')
                        and (was_done or (isinstance(legacy_provenance, dict)
                                         and legacy_provenance.get('review_protocol') == 'legacy'))
                        and path not in accepted):
                    reason, inputs, provenance = _legacy_evidence(
                        tree, path, worker, session,
                        Path(runtime) / 'logs' / tree.name, unaccepted, invalid)
                else:
                    reason, inputs, provenance = _evidence(
                        tree, path, worker, accepted, unaccepted, invalid,
                        recheck_context=recheck_context,
                        readonly_done=(not recheck_context and was_done
                                       and session.get('mode') == 'review'))
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                reason, inputs, provenance = 'invalid_evidence', None, None
            if reason:
                summary['rejected'][reason] = summary['rejected'].get(reason, 0) + 1
                summary['rejected_paths'][path] = reason
                if was_done:
                    worker['done'].remove(path)
                    if reason != 'missing_main' and path not in worker['pending']:
                        worker['pending'].append(path)
                continue
            if not recheck_context and _retry_guard_error(worker, path):
                worker['errors'].pop(path, None)
            worker.setdefault('inputs', {})[path] = inputs
            worker.setdefault('review_provenance', {})[path] = provenance
            if path in worker['pending']:
                worker['pending'].remove(path)
            if not was_done:
                worker['done'].append(path)
            worker.get('requeued_by', {}).pop(path, None)
            summary['retained' if was_done else 'restored'] += 1
        summary['remaining'] = len(worker['pending'])
        summaries.append(summary)
    return {'workers': summaries,
            **{key: sum(item[key] for item in summaries)
               for key in ('restored', 'remaining', 'retained', 'unverified_retained')}}

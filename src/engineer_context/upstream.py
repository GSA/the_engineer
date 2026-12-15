"""Material upstream change staleness check across Collector feeds, Kata tasks, and active packets."""
import copy
from datetime import datetime, timezone
import json
import re
import subprocess
from .collect import now
from .config import identity
from .packet import canonical_bytes, validate_packet
from .revalidate import build_collect_request, index_by_scope, merge_hint, new_hint, reread_plan
from .storage import _path, read_bounded, write_private_json

UPSTREAM_STALENESS_SCHEMA = 'engineer.upstream-staleness/v1'
CHANGE_SCHEMA = 'collector.change/v1'
CONSUMER_SCHEMA = 'collector.consumer/v1'
VALID_CLASSIFICATIONS = frozenset({'initial', 'identical', 'trivial', 'material'})
MATERIAL_CLASSIFICATIONS = frozenset({'initial', 'material'})
SAFE_CONSUMER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$')
RECEIPT_IN_LOCATOR_RE = re.compile(r'(?:^|/)(D\d+)(?:/|$)')


def _utc_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).strftime('%Y-%m-%dT%H:%M:%SZ')


def validate_consumer(name):
    if not isinstance(name, str) or not SAFE_CONSUMER_RE.fullmatch(name):
        raise ValueError('invalid consumer name')
    return name


def validate_change_event(event):
    if not isinstance(event, dict) or event.get('schema') != CHANGE_SCHEMA:
        raise ValueError('invalid collector change event schema')
    seq = event.get('seq')
    if type(seq) is not int or seq < 1:
        raise ValueError('invalid change event seq')
    classification = event.get('classification')
    if classification not in VALID_CLASSIFICATIONS:
        raise ValueError('invalid change event classification')
    origin = event.get('origin')
    if not isinstance(origin, dict):
        raise ValueError('invalid change event origin')
    upstream_id = identity(origin.get('upstream_id'))
    locator = identity(origin.get('locator'))
    receipt_id = identity(event.get('receipt_id'))
    prev_receipt = event.get('previous_receipt_id')
    if prev_receipt is not None:
        prev_receipt = identity(prev_receipt)
    upstream_key = identity(event.get('upstream_key'))
    upstream_version = str(event.get('upstream_version') or '')
    changed_fields = event.get('changed_fields') or []
    changed_sections = event.get('changed_sections') or []
    if not isinstance(changed_fields, list) or not all(isinstance(x, str) for x in changed_fields):
        raise ValueError('invalid changed_fields')
    if not isinstance(changed_sections, list) or not all(isinstance(x, str) for x in changed_sections):
        raise ValueError('invalid changed_sections')
    return {
        'schema': CHANGE_SCHEMA,
        'seq': seq,
        'observed_at': identity(event.get('observed_at')),
        'upstream_key': upstream_key,
        'origin': {
            'connector': str(origin.get('connector') or ''),
            'kind': str(origin.get('kind') or ''),
            'system': str(origin.get('system') or ''),
            'instance': origin.get('instance'),
            'upstream_id': upstream_id,
            'locator': locator,
        },
        'previous_receipt_id': prev_receipt,
        'receipt_id': receipt_id,
        'upstream_version': upstream_version,
        'classification': classification,
        'changed_fields': list(changed_fields),
        'changed_sections': list(changed_sections),
    }


def _read_changes_file(path, max_bytes=1048576):
    safe = _path(path)
    if not safe.exists():
        return []
    if not safe.is_file():
        raise ValueError('changes path must be a regular file')
    text = read_bounded(safe, max_bytes, 'changes input').decode('utf-8').strip()
    if not text:
        return []
    if text.startswith('[') or text.startswith('{'):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [validate_change_event(item) for item in parsed]
            if isinstance(parsed, dict) and isinstance(parsed.get('changes'), list):
                return [validate_change_event(item) for item in parsed['changes']]
        except json.JSONDecodeError:
            pass
    events = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            events.append(validate_change_event(json.loads(stripped)))
    return events


def load_consumer_cursor(bucket_path, consumer='engineer', max_bytes=1048576):
    safe_consumer = validate_consumer(consumer)
    root = _path(bucket_path)
    state_path = _path(root / 'state' / 'consumers' / f'{safe_consumer}.json')
    if not state_path.exists():
        return {
            'schema': CONSUMER_SCHEMA,
            'consumer': safe_consumer,
            'acked_seq': 0,
            'updated_at': None,
            'items': {},
        }
    if not state_path.is_file():
        raise ValueError('invalid consumer state file')
    data = json.loads(read_bounded(state_path, max_bytes, 'consumer state').decode('utf-8'))
    if not isinstance(data, dict) or data.get('schema') != CONSUMER_SCHEMA or data.get('consumer') != safe_consumer:
        raise ValueError('invalid consumer state payload')
    acked_seq = data.get('acked_seq', 0)
    if type(acked_seq) is not int or acked_seq < 0:
        raise ValueError('invalid acked_seq')
    items = data.get('items') if isinstance(data.get('items'), dict) else {}
    return {
        'schema': CONSUMER_SCHEMA,
        'consumer': safe_consumer,
        'acked_seq': acked_seq,
        'updated_at': data.get('updated_at'),
        'items': dict(items),
    }


def ack_upstream_changes(bucket_path, *, consumer='engineer', seq, max_bytes=1048576):
    safe_consumer = validate_consumer(consumer)
    if type(seq) is not int or seq < 0:
        raise ValueError('invalid sequence number for ack')
    root = _path(bucket_path)
    all_events = _read_changes_file(root / 'index' / 'changes.jsonl', max_bytes=max_bytes)
    max_seq = max((ev['seq'] for ev in all_events), default=0)
    if seq > max_seq:
        raise ValueError('ack sequence exceeds highest recorded change seq')
    state = load_consumer_cursor(root, safe_consumer, max_bytes=max_bytes)
    if seq > state['acked_seq']:
        state['acked_seq'] = seq
    state['updated_at'] = _utc_iso()
    state_path = _path(root / 'state' / 'consumers' / f'{safe_consumer}.json')
    write_private_json(state_path, state, max_bytes)
    return {
        'consumer': safe_consumer,
        'acked_seq': state['acked_seq'],
        'max_seq': max_seq,
        'updated_at': state['updated_at'],
    }


def load_kata_tasks(*, project=None, kata_executable='kata', timeout=30):
    argv = [kata_executable, 'list', '--status', 'open', '--limit', '100', '--json']
    if project:
        argv.extend(['--project', identity(project)])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise ValueError('failed to list open Kata tasks')
    payload = json.loads(proc.stdout)
    issues = payload.get('issues') if isinstance(payload, dict) else None
    if not isinstance(issues, list):
        raise ValueError('invalid Kata list output')
    return issues


def _normalize_locator_entry(value):
    if isinstance(value, str):
        loc = identity(value)
        match = RECEIPT_IN_LOCATOR_RE.search(loc)
        return {'superseded_by_receipt': match.group(1) if match else None, 'reread_locators': [loc]}
    if isinstance(value, dict):
        receipt = value.get('superseded_by_receipt') or value.get('receipt_id')
        if receipt is not None:
            receipt = identity(receipt)
        locs = value.get('reread_locators') or value.get('replacement_locators')
        if locs is None and value.get('locator'):
            locs = [value['locator']]
        if isinstance(locs, str):
            locs = [locs]
        norm_locs = [identity(x) for x in (locs or [])]
        return {'superseded_by_receipt': receipt, 'reread_locators': norm_locs}
    return {'superseded_by_receipt': None, 'reread_locators': []}


def _resolve_locator_hint(locator, norm_locator_map):
    if not isinstance(locator, str) or not norm_locator_map:
        return None
    if locator in norm_locator_map:
        return norm_locator_map[locator]
    base = locator.partition('#')[0]
    if base in norm_locator_map:
        return norm_locator_map[base]
    match = RECEIPT_IN_LOCATOR_RE.search(base)
    if match and match.group(1) in norm_locator_map:
        return norm_locator_map[match.group(1)]
    return None


def _locator_matches_upstream(locator, upstream_id, origin_loc):
    if not isinstance(locator, str):
        return False
    base = locator.partition('#')[0]
    if locator in (upstream_id, origin_loc) or base in (upstream_id, origin_loc):
        return True
    if not upstream_id:
        return False
    pattern = r'(?:^|/)' + re.escape(upstream_id) + r'(?:[/#]|$)'
    return bool(re.search(pattern, locator))


def _build_upstream_chains(all_events, active_events, *, material_only):
    """Build per-upstream_key state chaining ancestor receipts across trivial revisions."""
    events_by_key = {}
    for ev in sorted(all_events, key=lambda x: x['seq']):
        events_by_key.setdefault(ev['upstream_key'], []).append(ev)

    grouped_active = {}
    for ev in sorted(active_events, key=lambda x: x['seq']):
        if material_only and ev['classification'] not in MATERIAL_CLASSIFICATIONS:
            continue
        key = ev['upstream_key']
        ancestors = []
        satisfied = [ev['receipt_id']]
        for hist in events_by_key.get(key, []):
            if hist['seq'] <= ev['seq']:
                if hist['previous_receipt_id'] and hist['previous_receipt_id'] not in ancestors:
                    ancestors.append(hist['previous_receipt_id'])
                if hist['receipt_id'] != ev['receipt_id'] and hist['receipt_id'] not in ancestors:
                    ancestors.append(hist['receipt_id'])
            elif hist['classification'] not in MATERIAL_CLASSIFICATIONS:
                if hist['receipt_id'] not in satisfied:
                    satisfied.append(hist['receipt_id'])
        base_receipt = ancestors[0] if ancestors else ev['previous_receipt_id']
        item = grouped_active.get(key)
        if item is None:
            grouped_active[key] = {
                'upstream_key': key,
                'origin': copy.deepcopy(ev['origin']),
                'previous_receipt_id': base_receipt,
                'latest_receipt_id': ev['receipt_id'],
                'latest_upstream_version': ev['upstream_version'],
                'classification': ev['classification'],
                'changed_fields': list(ev['changed_fields']),
                'changed_sections': list(ev['changed_sections']),
                'ancestor_receipt_ids': ancestors,
                'satisfied_receipt_ids': satisfied,
                'seq': ev['seq'],
                'observed_at': ev['observed_at'],
            }
        else:
            item['latest_receipt_id'] = ev['receipt_id']
            item['latest_upstream_version'] = ev['upstream_version']
            item['classification'] = ev['classification']
            item['ancestor_receipt_ids'] = ancestors
            item['satisfied_receipt_ids'] = satisfied
            item['seq'] = ev['seq']
            item['observed_at'] = ev['observed_at']
            for field in ev['changed_fields']:
                if field not in item['changed_fields']:
                    item['changed_fields'].append(field)
            for section in ev['changed_sections']:
                if section not in item['changed_sections']:
                    item['changed_sections'].append(section)
    return grouped_active


def _load_events(bucket_path, changes_path, changes, since_seq, consumer, max_bytes):
    """Return (all_events, floor_seq) from inline changes, a changes file, or a bucket cursor."""
    floor_seq = since_seq if since_seq is not None else 0
    if changes is not None:
        if not isinstance(changes, list):
            raise ValueError('changes must be a list')
        return [validate_change_event(item) for item in changes], floor_seq
    if changes_path is not None:
        return _read_changes_file(changes_path, max_bytes=max_bytes), floor_seq
    if bucket_path is None:
        raise ValueError('specify bucket_path, changes_path, or changes')
    root = _path(bucket_path)
    if not root.is_dir():
        raise ValueError('bucket_path must be a directory')
    events = _read_changes_file(root / 'index' / 'changes.jsonl', max_bytes=max_bytes)
    if since_seq is None:
        floor_seq = load_consumer_cursor(root, consumer, max_bytes=max_bytes)['acked_seq']
    return events, floor_seq


def _update_hint(norm_locator_map, upd):
    return (
        norm_locator_map.get(upd['latest_receipt_id'])
        or norm_locator_map.get(upd['origin']['upstream_id'])
        or norm_locator_map.get(upd['origin']['locator'])
    )


def _packet_reread_hints(packets, reval_by_digest, norm_locator_map):
    """Per task issue_uid, collect supersession hints from revalidations and the locator map."""
    hints_by_uid = {}
    for pkt in packets:
        hints = hints_by_uid.setdefault(pkt['task']['issue_uid'], new_hint())
        rev = reval_by_digest.get(pkt['digest'])
        for chk in (rev.get('checks') or []) if rev is not None else []:
            if isinstance(chk, dict) and chk.get('status') == 'superseded':
                merge_hint(hints, chk.get('superseded_by_receipt'), chk.get('reread_locators') or [])
        for entry in pkt['business']:
            mapped = _resolve_locator_hint(entry['request']['locator'], norm_locator_map)
            if mapped is not None:
                merge_hint(hints, mapped['superseded_by_receipt'], mapped['reread_locators'])
    return hints_by_uid


def _affected_tasks(tasks, updates_by_key, norm_locator_map, task_reread_hints):
    """Return (affected task entries, satisfied (uid, upstream_key) pairs)."""
    affected = []
    satisfied_task_keys = set()
    for task in tasks or []:
        if not isinstance(task, dict):
            raise ValueError('invalid task record')
        issue = task.get('issue') if isinstance(task.get('issue'), dict) else task
        if issue.get('status', 'open') not in ('open', 'in_progress'):
            continue
        meta = issue.get('metadata') if isinstance(issue.get('metadata'), dict) else {}
        jira_key = meta.get('jira.key')
        task_receipt = meta.get('collector.receipt_id') or meta.get('context.receipt_id')
        task_version = str(meta.get('jira.upstream_version') or '')
        uid = str(issue.get('uid') or issue.get('issue_uid') or '')
        ref = str(issue.get('qualified_id') or issue.get('qualified_ref') or issue.get('ref') or issue.get('short_id') or uid)

        for upd in updates_by_key.values():
            upstream_id = upd['origin']['upstream_id']
            matches_key = bool(jira_key and jira_key == upstream_id)
            matches_receipt = bool(
                task_receipt
                and (
                    task_receipt in upd['ancestor_receipt_ids']
                    or (matches_key and task_receipt not in upd['satisfied_receipt_ids'])
                )
            )
            if not matches_key and not matches_receipt:
                continue
            if (
                (task_receipt and task_receipt in upd['satisfied_receipt_ids'])
                or (not task_receipt and task_version and task_version == upd['latest_upstream_version'])
                or (upd['classification'] == 'initial' and upd['previous_receipt_id'] is None
                    and not task_receipt and not task_version)
            ):
                if uid:
                    satisfied_task_keys.add((uid, upd['upstream_key']))
                continue

            hint = _update_hint(norm_locator_map, upd) or task_reread_hints.get(uid) or new_hint()
            affected.append({
                'ref': ref,
                'issue_uid': uid,
                'status': 'needs-reread',
                'upstream_id': upstream_id,
                'previous_receipt_id': task_receipt or upd['previous_receipt_id'],
                'latest_receipt_id': upd['latest_receipt_id'],
                'latest_upstream_version': upd['latest_upstream_version'],
                'classification': upd['classification'],
                'changed_fields': list(upd['changed_fields']),
                'changed_sections': list(upd['changed_sections']),
                'superseded_by_receipt': hint['superseded_by_receipt'],
                'reread_locators': list(hint['reread_locators']),
            })
            break
    return affected, satisfied_task_keys


def _affected_packet(pkt, rev, updates_by_key, norm_locator_map, satisfied_task_keys, task_match):
    """Build the needs-reread entry for one packet, or None when nothing affects it."""
    plan = reread_plan(pkt, rev) if rev is not None else None
    rev_checks = index_by_scope(rev.get('checks')) if rev is not None else {}
    uid = pkt['task']['issue_uid']
    hint = new_hint()
    matched_updates = []
    entry_replacements = {}

    def unchanged(index):
        return rev_checks.get(index, {}).get('status') == 'unchanged'

    def replace(index, mapped):
        entry_replacements[index] = mapped['reread_locators']
        merge_hint(hint, mapped['superseded_by_receipt'], mapped['reread_locators'])

    if plan is not None and plan['needs_reread']:
        hint['superseded_by_receipt'] = plan['superseded'][0]['superseded_by_receipt']
        for sup in plan['superseded']:
            merge_hint(hint, None, sup['reread_locators'])

    for index, entry in enumerate(pkt['business']):
        direct_hint = _resolve_locator_hint(entry['request']['locator'], norm_locator_map)
        # Only apply locator_map replacement when revalidation has not proven this scope unchanged
        if direct_hint is not None and direct_hint['reread_locators'] and not unchanged(index):
            replace(index, direct_hint)

    for upd in updates_by_key.values():
        if (uid, upd['upstream_key']) in satisfied_task_keys:
            continue
        upd_hint = _update_hint(norm_locator_map, upd)
        matched_scope = False
        for index, entry in enumerate(pkt['business']):
            if unchanged(index):
                continue
            if _locator_matches_upstream(entry['request']['locator'], upd['origin']['upstream_id'], upd['origin']['locator']):
                matched_scope = True
                if upd_hint and upd_hint['reread_locators']:
                    replace(index, upd_hint)
        if matched_scope and upd not in matched_updates:
            matched_updates.append(upd)

    # Attribute a task match to the packet only if revalidation has not proven the packet unchanged
    if not matched_updates and task_match is not None and not (rev_checks and all(unchanged(i) for i in rev_checks)):
        for upd in updates_by_key.values():
            if upd['latest_receipt_id'] == task_match['latest_receipt_id']:
                matched_updates.append(upd)
                upd_hint = _update_hint(norm_locator_map, upd)
                if upd_hint and not entry_replacements and len(pkt['business']) == 1 and upd_hint['reread_locators']:
                    replace(0, upd_hint)
                break

    needs_plan = plan is not None and plan['needs_reread']
    if not needs_plan and not matched_updates and not entry_replacements:
        return None

    pkt_entry = {
        'packet_id': pkt['packet_id'],
        'packet_digest': pkt['digest'],
        'task': copy.deepcopy(pkt['task']),
        'status': 'needs-reread',
        'superseded_by_receipt': hint['superseded_by_receipt'],
        'reread_locators': hint['reread_locators'],
        'collect_request': plan['collect_request'] if needs_plan else build_collect_request(pkt, entry_replacements),
    }
    if matched_updates:
        primary = matched_updates[-1]
        pkt_entry.update(
            upstream_id=primary['origin']['upstream_id'],
            previous_receipt_id=primary['previous_receipt_id'],
            latest_receipt_id=primary['latest_receipt_id'],
            latest_upstream_version=primary['latest_upstream_version'],
            changed_fields=list(dict.fromkeys(f for upd in matched_updates for f in upd['changed_fields'])),
            changed_sections=list(dict.fromkeys(s for upd in matched_updates for s in upd['changed_sections'])),
        )
    return pkt_entry


def check_upstream_changes(
    *,
    bucket_path=None,
    changes_path=None,
    changes=None,
    consumer='engineer',
    since_seq=None,
    material_only=True,
    tasks=None,
    packets=None,
    revalidations=None,
    locator_map=None,
    max_bytes=1048576,
):
    safe_consumer = validate_consumer(consumer) if consumer is not None else 'engineer'
    if since_seq is not None and (type(since_seq) is not int or since_seq < 0):
        raise ValueError('since_seq must be a non-negative integer')

    all_events, floor_seq = _load_events(bucket_path, changes_path, changes, since_seq, safe_consumer, max_bytes)
    active_events = [ev for ev in all_events if ev['seq'] > floor_seq]
    max_seq = max((ev['seq'] for ev in all_events), default=floor_seq)
    updates_by_key = _build_upstream_chains(all_events, active_events, material_only=material_only)

    norm_locator_map = {}
    if isinstance(locator_map, dict):
        norm_locator_map = {str(k): _normalize_locator_entry(v) for k, v in locator_map.items()}

    reval_by_digest = {
        rev['packet_digest']: rev
        for rev in revalidations or []
        if isinstance(rev, dict) and isinstance(rev.get('packet_digest'), str)
    }
    validated_packets = list(packets or [])
    for pkt in validated_packets:
        validate_packet(pkt)

    affected_tasks, satisfied_task_keys = _affected_tasks(
        tasks, updates_by_key, norm_locator_map,
        _packet_reread_hints(validated_packets, reval_by_digest, norm_locator_map))
    affected_task_uids = {entry['issue_uid']: entry for entry in affected_tasks if entry['issue_uid']}

    affected_packets = []
    for pkt in validated_packets:
        pkt_entry = _affected_packet(
            pkt, reval_by_digest.get(pkt['digest']), updates_by_key, norm_locator_map,
            satisfied_task_keys, affected_task_uids.get(pkt['task']['issue_uid']))
        if pkt_entry is not None:
            affected_packets.append(pkt_entry)

    material_events = [
        {
            'seq': upd['seq'],
            'upstream_key': upd['upstream_key'],
            'upstream_id': upd['origin']['upstream_id'],
            'previous_receipt_id': upd['previous_receipt_id'],
            'receipt_id': upd['latest_receipt_id'],
            'upstream_version': upd['latest_upstream_version'],
            'classification': upd['classification'],
            'changed_fields': upd['changed_fields'],
            'changed_sections': upd['changed_sections'],
        }
        for upd in updates_by_key.values()
    ]
    result = {
        'schema': UPSTREAM_STALENESS_SCHEMA,
        'observed_at': now(),
        'consumer': safe_consumer,
        'since_seq': floor_seq,
        'max_seq': max_seq,
        'material_only': bool(material_only),
        'status': 'needs-reread' if affected_tasks or affected_packets else 'ready',
        'material_changes': material_events,
        'affected_tasks': affected_tasks,
        'affected_packets': affected_packets,
    }
    canonical_bytes(result)
    return result


def apply_kata_notifications(report, *, kata_executable='kata', runner=None, timeout=30):
    """Set idempotent context.status=needs-reread metadata on affected Kata tasks."""
    if not isinstance(report, dict) or report.get('schema') != UPSTREAM_STALENESS_SCHEMA:
        raise ValueError('invalid upstream staleness report')
    if runner is None:
        def default_runner(argv):
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)
            if proc.returncode != 0:
                raise ValueError('kata meta set failed')
        runner = default_runner

    applied = []
    for task in report.get('affected_tasks') or []:
        ref = identity(task.get('ref') or task.get('issue_uid'))
        receipt_id = identity(task.get('latest_receipt_id'))
        commands = [
            [kata_executable, 'meta', 'set', ref, 'context.status', 'needs-reread', '--agent'],
            [kata_executable, 'meta', 'set', ref, 'context.latest_receipt_id', receipt_id, '--agent'],
        ]
        if task.get('reread_locators'):
            locs_json = json.dumps(task['reread_locators'], separators=(',', ':'))
            commands.append([kata_executable, 'meta', 'set', ref, 'context.reread_locators', locs_json, '--json-value', '--agent'])
        for cmd in commands:
            runner(cmd)
        applied.append({'ref': ref, 'latest_receipt_id': receipt_id, 'commands': len(commands)})
    return applied

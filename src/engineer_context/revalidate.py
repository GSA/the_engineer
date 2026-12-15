"""Point-in-time rechecks do not authorize actions or replace history."""
import copy
from contextlib import AsyncExitStack
from .collect import UnavailableClient, now
from .config import exact_fields, identity, parse_task
from .librarian import LibrarianClient, ProviderError
from .packet import canonical_bytes, canonical_digest, validate_packet

REVALIDATION_SCHEMA = 'engineer.context-revalidation/v1'
REREAD_PLAN_SCHEMA = 'engineer.context-reread-plan/v1'


def index_by_scope(items):
    """Map integer `scope` to its record, ignoring malformed entries."""
    return {item['scope']: item for item in items or [] if isinstance(item, dict) and type(item.get('scope')) is int}


def new_hint():
    return {'superseded_by_receipt': None, 'reread_locators': []}


def merge_hint(hint, receipt, locators):
    """Accumulate the first receipt and every distinct locator into `hint`."""
    if receipt and not hint['superseded_by_receipt']:
        hint['superseded_by_receipt'] = receipt
    for loc in locators:
        if loc not in hint['reread_locators']:
            hint['reread_locators'].append(loc)
    return hint


def build_collect_request(packet, replacements=None, *, max_locators=None):
    """Collect request for `packet`; `replacements` maps scope index to substitute locators."""
    required = {}
    for index, entry in enumerate(packet['business']):
        flag = bool(entry['required'])
        for loc in (replacements or {}).get(index) or [entry['request']['locator']]:
            required[loc] = required.get(loc, False) or flag
    if max_locators is not None and len(required) > max_locators:
        raise ValueError('reread plan exceeded max_business_locators')
    request = {'task': copy.deepcopy(packet['task']),
               'business': [{'locator': loc, 'required': flag} for loc, flag in required.items()]}
    if packet.get('run_ref') is not None:
        request['run_ref'] = packet['run_ref']
    return request


def _issue_supersession_error(issue):
    if not isinstance(issue, dict) or issue.get('status') != 'superseded':
        return None
    receipt = issue.get('superseded_by_receipt')
    locs = issue.get('reread_locators')
    if not isinstance(receipt, str) or not receipt.strip() or not isinstance(locs, list) or not locs:
        return None
    details = {'superseded_by_receipt': receipt, 'reread_locators': list(locs)}
    if isinstance(issue.get('published_at'), str) and issue['published_at'].strip():
        details['published_at'] = issue['published_at']
    reason = issue.get('reason') or f"qualified business evidence superseded by {receipt} ({', '.join(locs)})"
    return ProviderError('superseded', reason, details=details)


async def revalidate(config, packet, task):
    validate_packet(packet,task)
    async with AsyncExitStack() as stack:
        try:
            business=await stack.enter_async_context(LibrarianClient.open(config.librarian,config.limits))
        except ProviderError as error: business=UnavailableClient(error)
        return await revalidate_with_clients(config,packet,task,business)


async def revalidate_with_clients(config, packet, task, librarian):
    validate_packet(packet,task)
    if len(canonical_bytes(packet))>config.limits.max_bytes: raise ValueError('packet exceeded budget')
    result=dict(schema=REVALIDATION_SCHEMA,packet_digest=packet['digest'],task=copy.deepcopy(packet['task']),
                observed_at=now(),checks=[],readiness=packet['readiness'])

    def check(index,required,error=None):
        value=dict(provider='librarian',scope=index,required=required,status='unchanged' if error is None else error.status,
                   reason='point-in-time evidence unchanged' if error is None else error.reason)
        if error is not None and error.status=='superseded' and error.details:
            for key in ('superseded_by_receipt','reread_locators','published_at'):
                if key in error.details: value[key]=copy.deepcopy(error.details[key])
        result['checks'].append(value)
        if required and error is not None: result['readiness']='blocked'

    issues_by_scope = index_by_scope(packet.get('issues'))

    binding_error=None
    try:
        description=await librarian.describe(); status=await librarian.status()
        if status.get('fresh') is not True: raise ProviderError('stale','business context not fresh')
        if canonical_digest(description)!=canonical_digest(packet['providers'].get('librarian',{}).get('description')):
            raise ProviderError('changed','business binding changed')
    except ProviderError as error: binding_error=error

    for index,entry in enumerate(packet['business']):
        try:
            if binding_error: raise binding_error
            if entry['response'] is None:
                prior_sup = _issue_supersession_error(issues_by_scope.get(index))
                if prior_sup is not None:
                    try:
                        await librarian.get(entry['request']['locator'])
                    except ProviderError as live_err:
                        if live_err.status == 'superseded' and live_err.details:
                            raise live_err
                    raise prior_sup
                raise ProviderError('missing','historical evidence missing')
            observed=await librarian.get(entry['request']['locator'])
            if canonical_digest(observed)!=canonical_digest(entry['response']):
                raise ProviderError('changed','qualified evidence or immutable identity changed')
            check(index,entry['required'])
        except ProviderError as error: check(index,entry['required'],error)
    if len(canonical_bytes(result))>config.limits.max_bytes: raise ValueError('revalidation exceeded budget')
    return result


def reread_plan(packet, validation, *, max_locators=None):
    """Build an updated collect request swapping superseded locators for their D_new replacements."""
    validate_packet(packet)
    if not isinstance(validation, dict):
        raise ValueError('invalid revalidation receipt')
    exact_fields(validation, ['schema', 'packet_digest', 'task', 'observed_at', 'checks', 'readiness'])
    if validation['schema'] != REVALIDATION_SCHEMA:
        raise ValueError('unsupported revalidation schema')
    if validation['packet_digest'] != packet['digest'] or validation['task'] != packet['task']:
        raise ValueError('revalidation handoff mismatch')
    parse_task(validation['task'])
    checks = validation['checks']
    if not isinstance(checks, list):
        raise ValueError('invalid revalidation checks')

    checks_by_scope = {}
    for chk in checks:
        if not isinstance(chk, dict) or type(chk.get('scope')) is not int:
            raise ValueError('invalid revalidation check entry')
        scope = chk['scope']
        if scope < 0 or scope >= len(packet['business']) or scope in checks_by_scope:
            raise ValueError('invalid revalidation check scope')
        checks_by_scope[scope] = chk

    issues_by_scope = index_by_scope(packet.get('issues'))

    superseded_items = []
    replacements = {}
    for index, entry in enumerate(packet['business']):
        original_locator = identity(entry['request']['locator'])
        chk = checks_by_scope.get(index)
        source_meta = None
        if chk and chk.get('status') == 'superseded':
            source_meta = chk
        elif chk and chk.get('status') == 'missing':
            iss = issues_by_scope.get(index)
            if isinstance(iss, dict) and iss.get('status') == 'superseded':
                source_meta = iss
        if source_meta is not None:
            receipt = identity(source_meta.get('superseded_by_receipt'))
            reread_locs = source_meta.get('reread_locators')
            if not isinstance(reread_locs, list) or not reread_locs:
                raise ValueError('superseded check missing reread_locators')
            normalized_locs = [identity(loc) for loc in reread_locs]
            sup_entry = {
                'scope': index,
                'required': bool(entry['required']),
                'original_locator': original_locator,
                'superseded_by_receipt': receipt,
                'reread_locators': normalized_locs,
            }
            if source_meta.get('published_at') is not None:
                sup_entry['published_at'] = identity(source_meta['published_at'])
            superseded_items.append(sup_entry)
            replacements[index] = normalized_locs

    collect_request = build_collect_request(packet, replacements, max_locators=max_locators)
    if packet.get('run_ref') is not None:
        identity(packet['run_ref'])

    result = {
        'schema': REREAD_PLAN_SCHEMA,
        'packet_digest': packet['digest'],
        'task': copy.deepcopy(packet['task']),
        'needs_reread': bool(superseded_items),
        'superseded': superseded_items,
        'collect_request': collect_request,
    }
    canonical_bytes(result)
    return result

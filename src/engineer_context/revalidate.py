"""Point-in-time rechecks do not authorize actions or replace history."""
import copy
from contextlib import AsyncExitStack
from .collect import UnavailableClient, now
from .config import exact_fields, identity, parse_task
from .librarian import LibrarianClient, ProviderError
from .packet import canonical_bytes, canonical_digest, validate_packet

REVALIDATION_SCHEMA = 'engineer.context-revalidation/v1'
REREAD_PLAN_SCHEMA = 'engineer.context-reread-plan/v1'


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
            if entry['response'] is None: raise ProviderError('missing','historical evidence missing')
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

    superseded_items = []
    ordered_locators = []
    required_by_locator = {}

    def add_locator(locator, required):
        loc = identity(locator)
        if loc not in required_by_locator:
            ordered_locators.append(loc)
            required_by_locator[loc] = bool(required)
        elif required:
            required_by_locator[loc] = True

    for index, entry in enumerate(packet['business']):
        original_locator = identity(entry['request']['locator'])
        required = bool(entry['required'])
        chk = checks_by_scope.get(index)
        if chk and chk.get('status') == 'superseded':
            receipt = identity(chk.get('superseded_by_receipt'))
            reread_locs = chk.get('reread_locators')
            if not isinstance(reread_locs, list) or not reread_locs:
                raise ValueError('superseded check missing reread_locators')
            normalized_locs = [identity(loc) for loc in reread_locs]
            sup_entry = {
                'scope': index,
                'required': required,
                'original_locator': original_locator,
                'superseded_by_receipt': receipt,
                'reread_locators': normalized_locs,
            }
            if chk.get('published_at') is not None:
                sup_entry['published_at'] = identity(chk['published_at'])
            superseded_items.append(sup_entry)
            for loc in normalized_locs:
                add_locator(loc, required)
        else:
            add_locator(original_locator, required)

    business_request = [{'locator': loc, 'required': required_by_locator[loc]} for loc in ordered_locators]
    if max_locators is not None and len(business_request) > max_locators:
        raise ValueError('reread plan exceeded max_business_locators')

    collect_request = {'task': copy.deepcopy(packet['task']), 'business': business_request}
    if packet.get('run_ref') is not None:
        collect_request['run_ref'] = identity(packet['run_ref'])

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

"""Supported read-only MCP transport for qualified business evidence."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import json
import os
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from .config import identity
from .errors import ProviderError
from .packet import canonical_bytes

# Names (or LC_* prefix) the Librarian child may inherit beyond the MCP SDK's
# safe defaults; credentials such as model keys and tokens are never listed.
_INHERITED_ENV = frozenset({'HOME', 'USER', 'LOGNAME', 'SHELL', 'TERM', 'TMPDIR', 'TZ', 'LANG',
                            'LANGUAGE', 'VIRTUAL_ENV', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME',
                            'XDG_DATA_HOME', 'XDG_STATE_HOME'})


def child_environment():
    """Allow-listed environment for the Librarian process."""
    inherited = {name: value for name, value in os.environ.items()
                 if name in _INHERITED_ENV or name.startswith('LC_')}
    return {**get_default_environment(), **inherited}


def parse_supersession(payload):
    """Extract normalized supersession metadata when a receipt was replaced via correction_of."""
    if not isinstance(payload, dict):
        return None
    nested = payload.get('supersession') if isinstance(payload.get('supersession'), dict) else payload
    status = payload.get('status') or nested.get('status')
    receipt = nested.get('superseded_by_receipt') or nested.get('superseded_by') or payload.get('superseded_by_receipt')
    if status != 'superseded' and not receipt:
        return None
    try:
        receipt = identity(receipt)
    except ValueError:
        return None
    raw_locators = nested.get('reread_locators')
    if raw_locators is None:
        single = (nested.get('replacement_locator') or nested.get('reread_locator')
                  or nested.get('replacement_section_locator') or nested.get('matching_locator'))
        if single is not None:
            raw_locators = [single]
    if raw_locators is None:
        raw_locators = nested.get('replacement_locators')
    if raw_locators is None:
        base = (nested.get('replacement_document_locator') or nested.get('base_locator')
                or nested.get('document_locator') or nested.get('locator'))
        anchor = nested.get('anchor')
        if isinstance(base, str) and base.strip() and isinstance(anchor, str) and anchor.strip() and '#' not in base:
            single = f"{base}#{anchor.lstrip('#')}"
        else:
            single = base
        raw_locators = [single] if single is not None else []
    if isinstance(raw_locators, str):
        raw_locators = [raw_locators]
    if not isinstance(raw_locators, list) or not raw_locators:
        return None
    locators = []
    for item in raw_locators:
        try:
            loc = identity(item)
        except ValueError:
            return None
        if loc not in locators:
            locators.append(loc)
    details = {'superseded_by_receipt': receipt, 'reread_locators': locators}
    published_at = nested.get('published_at') or payload.get('published_at')
    if isinstance(published_at, str) and published_at.strip():
        details['published_at'] = identity(published_at)
    reason = f"qualified business evidence superseded by {receipt} ({', '.join(locators)})"
    return ProviderError('superseded', reason, details=details)


def _extract_error_json(text):
    if not isinstance(text, str):
        return None
    start = text.find('{')
    end = text.rfind('}')
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except Exception:
        return None
    return value if isinstance(value, dict) else None


class LibrarianClient:
    def __init__(self, session, binding, limits, info):
        self.session, self.binding, self.limits, self.info = session, binding, limits, info

    @classmethod
    @asynccontextmanager
    async def open(cls, binding, limits):
        args = ['--root', str(binding.root), '--timeout-seconds', str(limits.timeout_seconds)]
        # A legacy release needs its reader CLI named explicitly; the current
        # toolkit rejects that flag and resolves the module under --root.
        if binding.reader is not None:
            args += ['--reader', str(binding.reader)]
        if binding.selection is not None:
            args += ['--manifest', str(binding.selection)]
        params = StdioServerParameters(command=str(binding.executable), args=args, env=child_environment())
        try:
            # SDK transport owns shutdown; each request has its own timeout.
            with open(os.devnull, 'w') as errlog:
                async with stdio_client(params, errlog=errlog) as (read, write):
                    async with ClientSession(read, write) as session:
                        info = await asyncio.wait_for(session.initialize(), limits.timeout_seconds)
                        if (info.server_info.name, info.server_info.version) != ('the-librarian', '0.3.0'):
                            raise ProviderError('unavailable', 'unsupported Librarian identity')
                        tools = await asyncio.wait_for(session.list_tools(), limits.timeout_seconds)
                        if not {'status', 'get'} <= {tool.name for tool in tools.tools}:
                            raise ProviderError('unavailable', 'missing qualified read tools')
                        yield cls(session, binding, limits, info)
        except ProviderError:
            raise
        except Exception as error:
            # Task-group wrappers may contain source-bearing provider exceptions.
            raise ProviderError('unavailable', 'Librarian transport failed') from None

    async def describe(self):
        binding = {key: str(value) if value is not None else None for key, value in asdict(self.binding).items()}
        return {'identity_kind': 'configured', 'binding': binding,
                'server': {'name': self.info.server_info.name, 'version': self.info.server_info.version}}

    async def _call(self, name, arguments):
        try:
            result = await asyncio.wait_for(self.session.call_tool(name, arguments), self.limits.timeout_seconds)
            if len(result.content) != 1 or result.content[0].type != 'text':
                raise ValueError()
            text = result.content[0].text
            if len(text.encode('utf-8')) > self.limits.max_bytes:
                raise ValueError()
            if result.is_error:
                if name == 'get':
                    superseded = parse_supersession(_extract_error_json(text))
                    if superseded is not None:
                        raise superseded
                raise ValueError()
            value = json.loads(text)
            if not isinstance(value, dict): raise ValueError()
            canonical_bytes(value)
            return value
        except ProviderError:
            raise
        except Exception:
            raise ProviderError('unavailable', 'Librarian read failed or exceeded budget') from None

    async def status(self):
        result = await self._call('status', {})
        if result.get('fresh') is not True:
            raise ProviderError('stale', 'Librarian selected index is not fresh')
        return result

    async def get(self, locator):
        result = await self._call('get', {'locator': locator, 'format': 'full'})
        superseded = parse_supersession(result)
        if superseded is not None:
            raise superseded
        pieces = result.get('pieces')
        if not isinstance(pieces, list) or not pieces or 'handling' not in result:
            raise ProviderError('missing', 'qualified business evidence unavailable')
        required = {'locator', 'path', 'source_hash', 'line_start', 'line_end', 'text', 'reasons'}
        if any(not isinstance(piece, dict) or not required <= piece.keys() for piece in pieces):
            raise ProviderError('missing', 'qualified business pieces malformed')
        return result

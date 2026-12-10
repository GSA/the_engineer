"""Redistributable, zero-dependency cross-repository seam & orphan-handler scanner.

Scoped strictly to cross-repository and cross-layer architectural boundaries
(UI HTTP -> API Gateway -> CDK Stack -> Lambda Handler, orphan/stub handler
audits, SQS event-source wiring, and CloudFormation cross-stack imports).
The scanner is content-driven and project-agnostic: every seam and every
`detail` string is derived from text matched in the scanned files, and heuristic
findings are worded as possible mismatches. Intentionally avoids
intra-repository AST/PageRank indexing so output remains compact (<2-4 KB) and
grounded in exact file:line citations.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
import time

SCHEMA = 'engineer.cross-repo-seams/v1'
SKIP_DIRS = {'.git', 'node_modules', 'dist', 'build', 'cdk.out', '.venv', 'venv', '__pycache__', 'coverage', '.angular'}
SEAM_KINDS = (
    'ui_to_apigw_route',
    'apigw_to_lambda',
    'cdk_wires_lambda',
    'orphan_lambda_directory',
    'async_event_flow',
    'cfn_cross_stack_import',
    'canary_and_pattern_config',
)


@dataclass(frozen=True)
class ScanLimits:
    """Resource budget for one scan. Exceeding any budget truncates the scan and is reported."""
    max_file_bytes: int = 1048576
    max_files: int = 20000
    max_total_bytes: int = 67108864
    max_seconds: float = 30

    def __post_init__(self) -> None:
        for name in ('max_file_bytes', 'max_files', 'max_total_bytes', 'max_seconds'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
                raise ValueError(f'{name} must be positive')


@dataclass
class ScanResult:
    seams: list[dict]
    notes: list[str] = field(default_factory=list)


class _Source:
    """File access for one scan: enforces the budgets and reads each file at most once."""

    def __init__(self, limits: ScanLimits, clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self._clock = clock
        self._started = clock()
        self._cache: dict[Path, str] = {}
        self._admitted: set[Path] = set()
        self._total = 0
        self._oversize: set[Path] = set()
        self._files_exhausted = False
        self._time_exhausted = False
        self._read_exhausted = False

    def expired(self) -> bool:
        """True once the wall-clock budget is spent; callers stop starting new work."""
        if not self._time_exhausted and self._clock() - self._started >= self.limits.max_seconds:
            self._time_exhausted = True
        return self._time_exhausted

    @property
    def notes(self) -> list[str]:
        limits, notes = self.limits, []
        if self._files_exhausted:
            notes.append(f'file budget ({limits.max_files}) reached; remaining files were not scanned')
        if self._time_exhausted:
            notes.append(f'time budget ({limits.max_seconds:g}s) reached; scan stopped early')
        if self._read_exhausted:
            notes.append(f'read budget ({limits.max_total_bytes} bytes) reached; remaining files were not read')
        if self._oversize:
            notes.append(f'{len(self._oversize)} file(s) over {limits.max_file_bytes} bytes skipped')
        return notes

    def _admit(self, path: Path) -> bool:
        """Count `path` against the file budget once; False when the budget is spent."""
        if path in self._admitted:
            return True
        if len(self._admitted) >= self.limits.max_files:
            self._files_exhausted = True
            return False
        self._admitted.add(path)
        return True

    def read_text(self, path: Path) -> str:
        if path in self._cache:
            return self._cache[path]
        if self.expired() or not self._admit(path):
            return ''
        text = ''
        try:
            size = path.stat().st_size
            if size > self.limits.max_file_bytes:
                self._oversize.add(path)
            elif self._total + size > self.limits.max_total_bytes:
                self._read_exhausted = True
            else:
                with path.open('rb') as stream:
                    raw = stream.read(self.limits.max_file_bytes + 1)
                if len(raw) > self.limits.max_file_bytes:
                    self._oversize.add(path)
                else:
                    self._total += len(raw)
                    text = raw.decode('utf-8', errors='replace')
        except OSError:
            pass
        self._cache[path] = text
        return text

    def find_line_optional(self, path: Path, pattern: str) -> int | None:
        text = self.read_text(path)
        if not text:
            return None
        rx = re.compile(pattern)
        for idx, line in enumerate(text.splitlines(), start=1):
            if rx.search(line):
                return idx
        return None

    def find_line(self, path: Path, pattern: str, default: int = 1) -> int:
        found = self.find_line_optional(path, pattern)
        return found if found is not None else default

    def iter_files(self, root: Path, suffixes: tuple[str, ...] = ('.ts', '.js', '.py', '.json')):
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            if self.expired():
                return
            base = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in SKIP_DIRS and not d.startswith('.') and not (base / d).is_symlink()
            )
            for name in sorted(filenames):
                if name.endswith(('.spec.ts', '.test.ts', '.spec.js', '.test.js', '.d.ts')):
                    continue
                path = base / name
                if path.suffix not in suffixes or not path.is_file() or path.is_symlink():
                    continue
                if self.expired() or not self._admit(path):
                    return
                yield path


def resolve_repositories(repos: list[str | Path] | None = None, workspace_root: str | Path | None = None) -> dict[str, Path]:
    """Resolve explicit repository paths or discover repositories under workspace_root."""
    resolved: dict[str, Path] = {}
    if workspace_root is not None:
        base = Path(workspace_root).expanduser().resolve()
        if not base.is_dir():
            raise ValueError(f'workspace root is not a directory: {base}')
        for child in sorted(base.iterdir()):
            if child.is_dir() and not child.name.startswith('.'):
                resolved[child.name] = child.resolve()
    for raw in repos or ():
        path = Path(raw).expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f'repository path is not a directory: {path}')
        resolved[path.name] = path
    if not resolved:
        raise ValueError('at least one repository path or --workspace-root is required')
    return resolved


def _classify_handler_health(src: _Source, entry_path: Path) -> str | None:
    """Detect pre-AI stub, commented-out, or deprecated no-op Lambda handlers."""
    text = src.read_text(entry_path)
    if not text:
        return None
    lower = text.lower()
    if 'not in use' in lower or 'no longer in use' in lower or 'deprecated' in lower:
        return f'DEPRECATED MARKER: {entry_path.name} contains a "not in use" or "deprecated" marker.'
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    commented = [ln for ln in lines if ln.startswith('//') or ln.startswith('/*') or ln.startswith('*')]
    if len(commented) >= 8 and ('await ' in '\n'.join(commented) or 'try {' in '\n'.join(commented)):
        active_code = '\n'.join(ln for ln in lines if not (ln.startswith('//') or ln.startswith('/*') or ln.startswith('*')))
        if 'await ' not in active_code:
            return f'COMMENTED-OUT BODY: {entry_path.name} has 8+ comment lines containing code and no active `await`.'
    return None


def _discover_handlers(src: _Source, repo_map: dict[str, Path]) -> list[dict]:
    """Find Lambda handler directories across `assets/lambda/*` and `functions/*`."""
    handlers: list[dict] = []
    for repo_name, root in sorted(repo_map.items()):
        if src.expired():
            break
        for rel_parent, sub_candidates in [
            ('assets/lambda', ('index.ts', 'index.js', 'index.py', 'handler.ts', 'handler.py')),
            ('functions', ('src/index.ts', 'src/index.js', 'src/index.py', 'index.ts', 'index.py')),
        ]:
            parent = root / rel_parent
            if not parent.is_dir():
                continue
            for child in sorted(parent.iterdir()):
                if not child.is_dir() or child.name.startswith('.'):
                    continue
                if src.expired():
                    return handlers
                entry_rel = None
                for cand in sub_candidates:
                    if (child / cand).is_file():
                        entry_rel = f'{rel_parent}/{child.name}/{cand}'
                        break
                if entry_rel is None:
                    entry_rel = f'{rel_parent}/{child.name}'
                entry_abs = root / entry_rel
                stub_note = _classify_handler_health(src, entry_abs) if entry_abs.is_file() else None
                returns_batch_failures = False
                for src_file in src.iter_files(child, ('.ts', '.js', '.py')):
                    if 'batchItemFailures' in src.read_text(src_file):
                        returns_batch_failures = True
                        break
                handlers.append({
                    'repo': repo_name,
                    'root': root,
                    'name': child.name,
                    'dir_rel': f'{rel_parent}/{child.name}',
                    'entry_rel': entry_rel,
                    'stub_note': stub_note,
                    'returns_batch_failures': returns_batch_failures,
                })
    return handlers


def _resource_paths(c_text: str) -> dict[str, str]:
    """Map CDK resource variables to full paths, following chained and parent-variable addResource calls."""
    paths: dict[str, str] = {}
    for m in re.finditer(r'(?:const|let|var|this\.)\s*(\w+)\s*=\s*((?:(?!\n\s*(?:const|let|var|this\.)\b)[^;])+)', c_text):
        rhs = m.group(2)
        segs = re.findall(r'\.addResource\(\s*["\']([^"\']+)["\']\s*\)', rhs)
        if not segs:
            continue
        base = rhs.split('.addResource(', 1)[0].strip().split('.')[-1]
        parent = paths.get(base, '')
        paths[m.group(1)] = '/'.join(p for p in [parent.strip('/'), *(x.strip('/') for x in segs)] if p)
    return paths


def _receiver_path(receiver: str, paths: dict[str, str]) -> str | None:
    segs = re.findall(r'\.addResource\(\s*["\']([^"\']+)["\']\s*\)', receiver)
    if segs:
        base = receiver.split('.addResource(', 1)[0].strip().split('.')[-1]
        return '/'.join(p for p in [paths.get(base, '').strip('/'), *(x.strip('/') for x in segs)] if p)
    return paths.get(receiver.split('.')[-1])


def _route_segments(path: str) -> list[str]:
    cleaned = re.sub(r'\$\{[^}]+\}', '{}', path)
    return ['{}' if (x.startswith('{') or x.startswith(':')) else x for x in cleaned.strip('/').split('/') if x]


def _routes_match(ui_path: str, api_path: str) -> bool:
    """Whole-segment match; the UI path may carry an API base prefix before the API route."""
    ui, api = _route_segments(ui_path), _route_segments(api_path)
    if not api or len(ui) < len(api):
        return False
    return all(a == b or '{}' in (a, b) for a, b in zip(ui[-len(api):], api))


def _discover_cdk_files(src: _Source, repo_map: dict[str, Path]) -> list[tuple[str, Path, str, str]]:
    """Return (repo_name, abs_path, rel_path, text) for CDK/infrastructure files."""
    cdk_files: list[tuple[str, Path, str, str]] = []
    for repo_name, root in sorted(repo_map.items()):
        for path in src.iter_files(root, ('.ts', '.py')):
            rel = path.relative_to(root).as_posix()
            if any(seg in rel for seg in ('lib/', 'infrastructure/', 'cdk/', 'bin/')):
                text = src.read_text(path)
                if any(tok in text for tok in (
                    'aws-cdk', 'cdk-patterns', 'NodejsFunction', 'NodejsVersioned',
                    'addResource', 'addMethod', 'SqsEventSource', 'KinesisEventSource',
                    'Fn.importValue', 'StringParameter', 'CfnOutput', 'functions/', 'assets/lambda'
                )) or rel.endswith('constants.ts'):
                    cdk_files.append((repo_name, path, rel, text))
    return cdk_files


class _Emitter:
    """Collects seams, numbers them, and applies one dedup policy: one seam per (kind, key)."""

    def __init__(self) -> None:
        self.seams: list[dict] = []
        self._seen: set[tuple] = set()

    def claim(self, kind: str, *key: str) -> bool:
        """Return True the first time (kind, key) is seen; False for a duplicate."""
        token = (kind, *key)
        if token in self._seen:
            return False
        self._seen.add(token)
        return True

    def add(
        self,
        kind: str,
        s_repo: str,
        s_path: str,
        s_line: int,
        s_sym: str,
        t_repo: str,
        t_path: str,
        t_line: int,
        t_sym: str,
        resource: str,
        detail: str,
    ) -> None:
        self.seams.append({
            'seam_id': f'seam-{len(self.seams) + 1:04d}',
            'seam_kind': kind,
            'source_repo': s_repo,
            'source_path': s_path,
            'source_line': s_line,
            'source_symbol': s_sym,
            'target_repo': t_repo,
            'target_path': t_path,
            'target_line': t_line,
            'target_symbol': t_sym,
            'route_or_resource': resource,
            'detail': detail,
        })


def _cdk_lambda_seams(src: _Source, handlers: list[dict], cdk_files: list, emit: _Emitter) -> None:
    """CDK -> Lambda handler wiring (`cdk_wires_lambda`) and orphan handler detection."""
    for h in handlers:
        h_name = h['name']
        exact_pat = rf"['\"/`]{re.escape(h_name)}['\"/`]"
        matches: list[tuple[str, Path, str, int, str]] = []
        for c_repo, c_path, c_rel, c_text in cdk_files:
            if re.search(exact_pat, c_text):
                line_no = src.find_line(c_path, exact_pat)
                lines = c_text.splitlines()
                window = '\n'.join(lines[max(0, line_no - 15):min(len(lines), line_no + 5)])
                props = re.findall(r'this\.([a-zA-Z0-9_]+)\s*=', window)
                sym = f"Functions.{props[-1]}" if props else f"CDK:{Path(c_rel).stem}:{h_name}"
                matches.append((c_repo, c_path, c_rel, line_no, sym))

        if matches:
            # Prefer non-apigateway construct file first (e.g. lib/functions.ts or models/constants.ts)
            matches.sort(key=lambda item: (1 if 'apigateway' in item[2] else 0, item[0] != h['repo'], item[2]))
            c_repo, c_path, c_rel, line_no, sym = matches[0]
            notes = [f"CDK {c_repo}:{c_rel} wires {h['repo']}:{h['entry_rel']}"]
            if h['stub_note']:
                notes.append(h['stub_note'])
            emit.add(
                'cdk_wires_lambda',
                c_repo,
                c_rel,
                line_no,
                sym,
                h['repo'],
                h['entry_rel'],
                1,
                f"{h_name}.handler",
                f"lambda:{h_name}",
                ' | '.join(notes),
            )
        else:
            default_cdk = 'lib/functions.ts' if (h['root'] / 'lib/functions.ts').is_file() else 'CDK'
            orphan_notes = [
                f"{h['dir_rel']} exists in {h['repo']} but its name was not found in any scanned CDK/infrastructure file."
            ]
            if h['stub_note']:
                orphan_notes.append(h['stub_note'])
            emit.add(
                'orphan_lambda_directory',
                h['repo'],
                h['entry_rel'],
                1,
                f"{h_name}.handler [STUB]" if h['stub_note'] else f"{h_name}.handler",
                h['repo'],
                default_cdk,
                1,
                'UNWIRED_IN_CDK',
                f"orphan:{h_name}",
                ' | '.join(orphan_notes),
            )


def _find_apigw_routes(cdk_files: list) -> list[dict]:
    """Collect every `addMethod(<verb>)` call in CDK files as an API Gateway route."""
    routes: list[dict] = []
    for c_repo, _c_path, c_rel, c_text in cdk_files:
        resource_paths = _resource_paths(c_text)
        for match in re.finditer(
            r'([\w.]*(?:\([^()]*\)[\w.]*)*)\.addMethod\(\s*["\'](GET|POST|PUT|DELETE|PATCH)["\']([^\n;]*)',
            c_text,
        ):
            res_expr, verb, rest = match.group(1), match.group(2), match.group(3)
            line_no = c_text[:match.start()].count('\n') + 1
            res_seg = _receiver_path(res_expr, resource_paths) or res_expr.split('.')[-1]
            routes.append({
                'repo': c_repo,
                'path': c_rel,
                'line': line_no,
                'verb': verb,
                'route': f"{verb} /{res_seg.strip('/')}",
                'segment': res_seg.strip('/'),
                'rest': rest,
                'text': c_text,
            })
    return routes


def _apigw_lambda_seams(src: _Source, routes: list[dict], handlers: list[dict], emit: _Emitter) -> None:
    """API Gateway route -> Lambda handler (`apigw_to_lambda`), flagging verb mismatches."""
    for route in routes:
        c_repo, c_rel, line_no = route['repo'], route['path'], route['line']
        verb, route_str = route['verb'], route['route']
        for h in handlers:
            h_token = h['name']
            h_camel = re.sub(r'-([a-z])', lambda m: m.group(1).upper(), h_token)
            if not (h_token in route['rest'] or h_camel in route['rest'] or (h_token in route['text'] and len(handlers) == 1)):
                continue
            if not emit.claim('apigw_to_lambda', c_repo, c_rel, route_str):
                continue
            lam_abs = h['root'] / h['entry_rel']
            lam_text = src.read_text(lam_abs)
            sym = f"{h['name']}.handler"
            detail = f"API Gateway {route_str} in {c_repo}:{c_rel} invokes {h['repo']}:{h['entry_rel']}."
            if re.search(r'httpMethod', lam_text) and not re.search(rf"""['"]{verb}['"]""", lam_text):
                sym = f"{sym} [ROUTE_MISMATCH]"
                detail = (
                    f"POSSIBLE MISMATCH: {c_repo}:{c_rel}:L{line_no} wires {route_str} to "
                    f"{h['repo']}:{h['entry_rel']}, which mentions httpMethod "
                    f"but contains no quoted '{verb}' string."
                )
            emit.add(
                'apigw_to_lambda',
                c_repo,
                c_rel,
                line_no,
                f"{Path(c_rel).stem}:{route_str}",
                h['repo'],
                h['entry_rel'],
                src.find_line(lam_abs, r'export|handler|httpMethod'),
                sym,
                route_str,
                detail,
            )


def _async_event_seams(src: _Source, handlers: list[dict], cdk_files: list, emit: _Emitter) -> None:
    """SqsEventSource -> handler (`async_event_flow`), flagging batch-failure mismatches."""
    for c_repo, _c_path, c_rel, c_text in cdk_files:
        for sqs_match in re.finditer(r'(?:(\w+)\s*\.addEventSource\(\s*)?new\s+[a-zA-Z0-9_.]*SqsEventSource\(([^)]*)\)', c_text):
            sqs_args = sqs_match.group(2)
            line_no = c_text[:sqs_match.start()].count('\n') + 1
            reports_failures = bool(re.search(r'reportBatchItemFailures\s*:\s*true', sqs_args))
            repo_handlers = [x for x in handlers if x['repo'] == c_repo]
            receiver = sqs_match.group(1)
            if receiver:
                decl = re.search(rf'\b{re.escape(receiver)}\s*=\s*([^;]*)', c_text)
                scoped = [x for x in repo_handlers if decl and x['name'] in decl.group(1)]
                repo_handlers = scoped or repo_handlers
            for h in repo_handlers:
                if not (h['name'] in c_text or len(repo_handlers) == 1):
                    continue
                if not emit.claim('async_event_flow', c_repo, c_rel, h['entry_rel']):
                    continue
                mismatch = h['returns_batch_failures'] and not reports_failures
                emit.add(
                    'async_event_flow',
                    c_repo,
                    c_rel,
                    line_no,
                    f"{Path(c_rel).stem}:SqsEventSource",
                    h['repo'],
                    h['entry_rel'],
                    1,
                    f"{h['name']}.handler [BATCH_FAILURE_MISMATCH]" if mismatch else f"{h['name']}.handler",
                    f"SQS -> {h['name']}",
                    (
                        f"POSSIBLE MISMATCH: source under {h['repo']}:{h['dir_rel']} mentions batchItemFailures, "
                        f"but the SqsEventSource at {c_repo}:{c_rel}:L{line_no} has no reportBatchItemFailures: true in its arguments."
                        if mismatch
                        else f"{c_repo}:{c_rel}:L{line_no} SqsEventSource triggers {h['repo']}:{h['entry_rel']}."
                    ),
                )


def _ui_route_seams(src: _Source, repo_map: dict[str, Path], routes: list[dict], emit: _Emitter) -> None:
    """UI HTTP calls -> discovered API Gateway routes (`ui_to_apigw_route`) across any repository."""
    for repo_name, root in sorted(repo_map.items()):
        for path in src.iter_files(root, ('.ts', '.js')):
            rel = path.relative_to(root).as_posix()
            if not any(tok in rel.lower() for tok in ('service', 'client', 'api')):
                continue
            text = src.read_text(path)
            for http_match in re.finditer(
                r'\bhttp\.(get|post|put|delete|patch)\b[^\n;]*?["\'`](/[a-zA-Z0-9_{}/-]+)["\'`]',
                text,
            ):
                verb = http_match.group(1).upper()
                url_path = http_match.group(2)
                ui_line = text[:http_match.start()].count('\n') + 1
                for gw in routes:
                    if gw['verb'] == verb and gw['segment'] and _routes_match(url_path, gw['segment']):
                        if not emit.claim('ui_to_apigw_route', repo_name, rel, gw['route']):
                            continue
                        emit.add(
                            'ui_to_apigw_route',
                            repo_name,
                            rel,
                            ui_line,
                            f"{Path(rel).stem}:{verb} {url_path}",
                            gw['repo'],
                            gw['path'],
                            gw['line'],
                            f"{Path(gw['path']).stem}:{gw['route']}",
                            gw['route'],
                            f"UI HTTP {verb} {url_path} in {repo_name}:{rel} -> API Gateway {gw['route']} in {gw['repo']}:{gw['path']}",
                        )


def _cfn_import_seams(src: _Source, cdk_files: list, emit: _Emitter) -> None:
    """CloudFormation `Fn.importValue` cross-stack imports (`cfn_cross_stack_import`)."""
    for c_repo, c_path, c_rel, c_text in cdk_files:
        if 'Fn.importValue' in c_text:
            line_no = src.find_line(c_path, r'Fn\.importValue')
            emit.add(
                'cfn_cross_stack_import',
                c_repo,
                c_rel,
                line_no,
                f'{Path(c_rel).stem}.importValue',
                c_repo,
                c_rel,
                line_no,
                'CloudFormationExport',
                'Fn.importValue',
                f'{c_repo}:{c_rel}:L{line_no} imports cross-stack CloudFormation export via Fn.importValue.',
            )


def _canary_seams(src: _Source, cdk_files: list, emit: _Emitter) -> None:
    """Canary / blue-green deployment settings (`canary_and_pattern_config`)."""
    for c_repo, c_path, c_rel, c_text in cdk_files:
        if 'trafficShifting' in c_text or ('blueGreen' in c_text and 'cdk-patterns' in c_text):
            line_no = src.find_line(c_path, r'trafficShifting|blueGreen')
            emit.add(
                'canary_and_pattern_config',
                c_repo,
                c_rel,
                line_no,
                f'{Path(c_rel).stem}.canaryConfig',
                c_repo,
                c_rel,
                line_no,
                'trafficShifting',
                'canary:blueGreen',
                f'{c_repo}:{c_rel}:L{line_no} contains a trafficShifting or blueGreen deployment setting.',
            )


def scan(repo_map: dict[str, Path], limits: ScanLimits | None = None, clock: Callable[[], float] = time.monotonic) -> ScanResult:
    """Scan repositories within `limits`; `notes` says which budget truncated the scan."""
    src = _Source(limits or ScanLimits(), clock)
    emit = _Emitter()
    handlers = _discover_handlers(src, repo_map)
    cdk_files = _discover_cdk_files(src, repo_map)
    routes = _find_apigw_routes(cdk_files)
    for phase in (
        lambda: _cdk_lambda_seams(src, handlers, cdk_files, emit),
        lambda: _apigw_lambda_seams(src, routes, handlers, emit),
        lambda: _async_event_seams(src, handlers, cdk_files, emit),
        lambda: _ui_route_seams(src, repo_map, routes, emit),
        lambda: _cfn_import_seams(src, cdk_files, emit),
        lambda: _canary_seams(src, cdk_files, emit),
    ):
        if src.expired():
            break
        phase()
    return ScanResult(emit.seams, src.notes)


def scan_seams(repo_map: dict[str, Path], limits: ScanLimits | None = None) -> list[dict]:
    """Scan supplied repositories for cross-repository and cross-layer seams."""
    return scan(repo_map, limits).seams


def filter_seams(seams: list[dict], query: str = '', kind: str = '') -> list[dict]:
    """Filter seams by case-insensitive substring query and/or seam_kind."""
    q = query.strip().lower()
    k = kind.strip().lower()
    results = []
    for s in seams:
        if k and s['seam_kind'].lower() != k:
            continue
        if q:
            haystack = ' '.join(
                str(s.get(field, ''))
                for field in (
                    'seam_kind', 'source_repo', 'source_path', 'source_symbol',
                    'target_repo', 'target_path', 'target_symbol', 'route_or_resource', 'detail'
                )
            ).lower()
            if q not in haystack:
                continue
        results.append(s)
    return results


def render_seams(
    repo_map: dict[str, Path], seams: list[dict], fmt: str = 'compact', max_chars: int = 4000,
    notes: list[str] | None = None,
) -> str:
    """Render filtered seams in compact 1-line text, Markdown table, or JSON."""
    if max_chars <= 0:
        raise ValueError('max_chars must be positive')
    if fmt not in ('compact', 'markdown', 'json'):
        raise ValueError('format must be compact, markdown, or json')

    by_kind: dict[str, int] = {}
    for s in seams:
        by_kind[s['seam_kind']] = by_kind.get(s['seam_kind'], 0) + 1

    if fmt == 'json':
        payload = {
            'schema': SCHEMA,
            'repositories': sorted(repo_map.keys()),
            'total_seams': len(seams),
            'counts_by_kind': by_kind,
            'seams': seams,
        }
        if notes:
            payload['scan_truncated'] = list(notes)
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if len(raw) <= max_chars:
            return raw
        # Trim seams list to fit max_chars while preserving valid JSON
        kept = list(seams)
        while kept and len(raw) > max_chars:
            kept.pop()
            payload['seams'] = kept
            payload['truncated'] = True
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if len(raw) > max_chars:
            raise ValueError(
                f'max_chars ({max_chars}) is too small for the minimum JSON seam envelope ({len(raw)} chars)'
            )
        return raw

    if fmt == 'markdown':
        lines = [
            f'# Cross-Repository Seam Map ({len(seams)} seams across {len(repo_map)} repos)',
            '',
            '| Seam Kind | Source (`repo:path:line`) | Route / Resource | Target (`repo:path:line`) | Detail |',
            '| --- | --- | --- | --- | --- |',
        ]
        # Scan-budget notes come first so output clipping never hides them.
        lines[1:1] = [f'> scan truncated: {note}' for note in notes or ()]
        for s in seams:
            src = f"`{s['source_repo']}:{s['source_path']}:L{s['source_line']}` ({s['source_symbol']})"
            tgt = f"`{s['target_repo']}:{s['target_path']}:L{s['target_line']}` ({s['target_symbol']})"
            lines.append(f"| `{s['seam_kind']}` | {src} | `{s['route_or_resource']}` | {tgt} | {s['detail']} |")
    else:
        summary = ', '.join(f'{k}={v}' for k, v in sorted(by_kind.items())) or 'none'
        lines = [f'# Cross-Repo Seams: {len(seams)} matched ({summary}) across {sorted(repo_map.keys())}']
        lines.extend(f'# scan truncated: {note}' for note in notes or ())
        for s in seams:
            lines.append(
                f"[{s['seam_kind']}] {s['source_repo']}:{s['source_path']}:L{s['source_line']} ({s['source_symbol']}) "
                f"--[{s['route_or_resource']}]--> "
                f"{s['target_repo']}:{s['target_path']}:L{s['target_line']} ({s['target_symbol']}) | {s['detail']}"
            )

    footer = f'... [truncated to {max_chars} chars; narrow --query or --kind]'
    output_lines: list[str] = []
    used = 0
    for idx, line in enumerate(lines):
        addition = len(line) + (1 if output_lines else 0)
        needs_footer = idx < len(lines) - 1
        reserve = (len(footer) + 1) if needs_footer else 0
        if used + addition + reserve > max_chars and output_lines:
            if used + len(footer) + 1 <= max_chars:
                output_lines.append(footer)
            break
        output_lines.append(line)
        used += addition
    return '\n'.join(output_lines)[:max_chars]


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the seam-scan options; shared by `engineer-seams` and `engineer-context seams`."""
    parser.add_argument('--repos', nargs='*', default=[], help='Explicit repository root directories to scan')
    parser.add_argument('--workspace-root', type=Path, default=None, help='Parent directory containing multiple repositories')
    parser.add_argument('--query', default='', help='Case-insensitive substring filter across repos, routes, symbols, or paths')
    parser.add_argument('--kind', default='', choices=['', *SEAM_KINDS], help='Filter to a specific seam kind')
    parser.add_argument('--format', default='compact', choices=['compact', 'markdown', 'json'], help='Output format (default: compact)')
    parser.add_argument('--max-chars', type=int, default=4000, help='Maximum output characters (default: 4000)')
    defaults = ScanLimits()
    parser.add_argument('--max-files', type=int, default=defaults.max_files, help='Maximum source files to scan (default: %(default)s)')
    parser.add_argument('--max-file-bytes', type=int, default=defaults.max_file_bytes, help='Skip files larger than this (default: %(default)s)')
    parser.add_argument('--max-total-bytes', type=int, default=defaults.max_total_bytes, help='Maximum bytes read in total (default: %(default)s)')
    parser.add_argument('--max-seconds', type=float, default=defaults.max_seconds, help='Wall-clock budget in seconds (default: %(default)s)')


def run(args: argparse.Namespace) -> str:
    """Run the scan described by parsed `add_arguments` options and return the rendered report."""
    repo_map = resolve_repositories(args.repos, args.workspace_root)
    limits = ScanLimits(args.max_file_bytes, args.max_files, args.max_total_bytes, args.max_seconds)
    result = scan(repo_map, limits)
    matched = filter_seams(result.seams, query=args.query, kind=args.kind)
    return render_seams(repo_map, matched, fmt=args.format, max_chars=args.max_chars, notes=result.notes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args(argv)
    try:
        print(run(args))
        return 0
    except (ValueError, OSError) as exc:
        print(f'Invalid seam scan input: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

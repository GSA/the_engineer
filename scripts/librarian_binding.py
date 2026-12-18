"""Optional Librarian MCP binding: resolve, validate and rebind it, and report unmanaged bindings."""

import json
import os
from pathlib import Path
import pwd
import re
import subprocess

import env_core


def librarian_binding(corpus, executable=None, reader=None, root=None, selection=None):
    explicit = (executable, root)
    # The current toolkit resolves its reader module under --root; only a legacy
    # release takes the reader CLI as an argument, so it stays optional.
    if any(value is not None for value in (*explicit, reader, selection)) and not all(explicit):
        raise RuntimeError("--librarian-executable and --librarian-root must be supplied together")
    if all(explicit):
        server = executable.expanduser().resolve()
        reader = reader.expanduser().resolve() if reader is not None else None
        root = root.expanduser().resolve()
        selection = selection.expanduser().resolve() if selection is not None else None
        if selection is not None and not selection.is_relative_to(root):
            raise RuntimeError("--librarian-selection must stay within --librarian-root")
    else:
        root = corpus
        server = corpus / "tools/context-mcp/.venv/bin/qualified-context-mcp"
        reader = corpus / "tools/context-index/context_index.py"
        selection = None
    return server, reader, root, selection


LIBRARIAN_CONFIG_KEYS = ("corpus", "librarian_executable", "librarian_reader",
                         "librarian_root", "librarian_selection", "librarian_mcp_name")


def validate_librarian_mcp_name(name):
    if name is None:
        return None
    name = str(name).strip()
    if not name or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise RuntimeError("Librarian MCP server name must be a non-empty alphanumeric/hyphen/underscore identifier")
    if name in env_core.DEV_TOOL_MCP_SERVERS:
        raise RuntimeError(f"Librarian MCP server name cannot conflict with {name}")
    return name


def is_librarian_mcp_entry(name, server):
    if not isinstance(server, dict):
        return False
    command = Path(str(server.get("command", ""))).name
    return (
        name == LIBRARIAN_MCP_SERVER
        or str(name).endswith("-librarian")
        or command in LIBRARIAN_COMMANDS
    )


def ensure_available_librarian_mcp_name(name, servers, path):
    if not isinstance(servers, dict) or name not in servers:
        return
    if not is_librarian_mcp_entry(name, servers.get(name)):
        raise RuntimeError(f"MCP server name {name!r} is already used by a non-Librarian MCP server in {path}")


def detect_librarian_mcp_name(saved_config=None, saved_mcp_servers=None, explicit=None):
    explicit = validate_librarian_mcp_name(explicit)
    if explicit is not None:
        return explicit
    if isinstance(saved_config, dict) and saved_config.get("librarian_mcp_name"):
        return validate_librarian_mcp_name(saved_config["librarian_mcp_name"])
    if isinstance(saved_mcp_servers, dict):
        if LIBRARIAN_MCP_SERVER in saved_mcp_servers:
            return LIBRARIAN_MCP_SERVER
        for name, entry in saved_mcp_servers.items():
            if is_librarian_mcp_entry(name, entry):
                return name
    return LIBRARIAN_MCP_SERVER


def check_librarian_binding(corpus, executable=None, reader=None, root=None, selection=None):
    """Resolve and verify an optional Librarian binding before any configuration is written.

    Returns ``(server, reader, root, selection, help_output)``; ``help_output`` is what
    ``server --help`` printed, so callers can look for optional flags.
    """
    server, reader, root, selection = librarian_binding(corpus, executable, reader, root, selection)
    for path in (server,) + ((reader,) if reader is not None else ()):
        if not path.is_file() or not os.access(path, os.R_OK):
            raise RuntimeError(f"missing readable prerequisite: {path}")
    if not os.access(server, os.X_OK):
        raise RuntimeError(f"Librarian executable is not executable: {server}")
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        raise RuntimeError(f"missing readable and searchable Librarian root: {root}")
    if selection is not None and (not selection.is_file() or not os.access(selection, os.R_OK)):
        raise RuntimeError(f"missing readable Librarian selection: {selection}")
    try:
        help_result = subprocess.run([str(server), "--help"], text=True, capture_output=True,
                                     check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        detail = error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) else str(error)
        raise RuntimeError(f"Librarian runtime/dependencies unavailable: {detail}") from error
    return server, reader, root, selection, help_result.stdout + help_result.stderr


PI_AUDIT_LABEL = "pi-forge"

COPILOT_AUDIT_LABEL = "copilot"

COPILOT_TOOLS = ["status", "search", "get", "get_many", "catalog", "review_events"]

AUDIT_FLAGS = ("--audit-log", "--agent-label")

LIBRARIAN_COMMANDS = ("librarian-mcp", "qualified-context-mcp")

DEFAULT_LIBRARIAN_MCP_SERVER = "the-librarian"

LIBRARIAN_MCP_SERVER = DEFAULT_LIBRARIAN_MCP_SERVER


def audit_args(label):
    """Opt-in private audit: a bare --audit-log writes <root>/.local/audit/<label>-mcp-access.jsonl."""
    return ["--audit-log", "--agent-label", label]


def librarian_supports_audit(help_text):
    return all(flag in help_text for flag in AUDIT_FLAGS)


def librarian_server_args(root, reader, selection, label=None):
    args = ["--root", str(root)]
    if reader is not None:
        args.extend(["--reader", str(reader)])
    if selection is not None:
        args.extend(["--manifest", str(selection)])
    return args + (audit_args(label) if label else [])


def unmanaged_binding_candidates():
    """Client configs that may hold a Librarian binding but are not owned by configure-librarian."""
    try:
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        home = Path.home()
    return [home / ".copilot/mcp-config.json", env_core.RUNTIME_ROOT / ".pi/mcp.json",
            env_core.RUNTIME_ROOT / ".github/mcp.json", env_core.GLOBAL_PI / "mcp.json"]


def unmanaged_binding_report(paths, managed=()):
    """Describe, without modifying, Librarian bindings outside configure-librarian's ownership."""
    skip = {Path(path).resolve() for path in managed}
    lines = []
    for path in paths:
        path = Path(path)
        if not path.is_file() or path.resolve() in skip:
            continue
        try:
            servers = json.loads(path.read_text()).get("mcpServers", {})
            if not isinstance(servers, dict):
                raise ValueError("mcpServers is not an object")
        except (OSError, ValueError, AttributeError):
            lines.append(f"Unmanaged binding {path}: unreadable; not inspected or modified")
            continue
        for name, server in servers.items():
            if not isinstance(server, dict):
                continue
            args = server.get("args", [])
            if not is_librarian_mcp_entry(name, server):
                continue
            args = args if isinstance(args, list) else []
            if "--audit-log" in args and "--agent-label" in args[:-1:]:
                label = args[args.index("--agent-label") + 1]
                lines.append(f"Unmanaged binding {path}: {name} audit label {label}; not modified")
            else:
                lines.append(f"Unmanaged binding {path}: {name} has no audit flags; not modified. "
                             "To audit it, add `--audit-log --agent-label LABEL` yourself with a "
                             f"label distinct from {PI_AUDIT_LABEL} and {COPILOT_AUDIT_LABEL}.")
    return lines


def _prepare_copilot_librarian_target(copilot_config, explicit_mcp_name, default_server_name):
    if copilot_config is None:
        return None
    copilot_path = Path(copilot_config).expanduser().resolve()
    copilot, servers = env_core._load_mcp_config(copilot_path)
    existing_entry = next(
        (old_entry for old_name, old_entry in servers.items() if is_librarian_mcp_entry(old_name, old_entry)),
        None,
    )
    server_name = explicit_mcp_name or next(
        (old_name for old_name, old_entry in servers.items() if is_librarian_mcp_entry(old_name, old_entry)),
        default_server_name,
    )
    ensure_available_librarian_mcp_name(server_name, servers, copilot_path)
    return copilot_path, copilot, servers, server_name, existing_entry


def _write_copilot_librarian_mcp(target, server, root, reader, selection, audit):
    if target is None:
        return
    copilot_path, copilot, servers, server_name, existing_entry = target
    entry = servers.get(server_name) or existing_entry
    entry = dict(entry) if isinstance(entry, dict) else {"type": "local", "tools": COPILOT_TOOLS, "timeout": 60000}
    entry.update({
        "command": str(server),
        "cwd": str(root),
        "args": librarian_server_args(root, reader, selection, COPILOT_AUDIT_LABEL if audit else None),
    })
    for old_name, old_entry in list(servers.items()):
        if old_name != server_name and is_librarian_mcp_entry(old_name, old_entry):
            servers.pop(old_name, None)
    servers[server_name] = entry
    copilot["mcpServers"] = servers
    copilot_path.parent.mkdir(parents=True, exist_ok=True)
    env_core.json_write(copilot_path, copilot, replace=True)


def _print_librarian_audit_status(root, audit, can_audit, previously_audited, copilot_path):
    print(f"Librarian MCP provider bound to {root}")
    audit_dir = root / ".local/audit"
    if audit:
        labels = [PI_AUDIT_LABEL] + ([COPILOT_AUDIT_LABEL] if copilot_path is not None else [])
        print("Audit: enabled for " + ", ".join(f"{label} -> {audit_dir}/{label}-mcp-access.jsonl"
                                                for label in labels))
        print("Activation: running clients keep their old binding until restarted; start a new "
              "Pi/Forge session (or restart Copilot) to pick up the audit flags. Records appear "
              f"only for calls made after that restart. Summarize with librarian-audit --root {root} report.")
    elif not can_audit:
        print("Audit: unavailable; the installed adapter lacks "
              f"{' and '.join(AUDIT_FLAGS)}. Reinstall it, then rerun with --audit.")
    else:
        print("Audit: disabled" + (" (previous audit flags removed)" if previously_audited else "")
              + "; pass --audit to record every returned payload privately.")
    for line in unmanaged_binding_report(unmanaged_binding_candidates(),
                                         managed=[copilot_path] if copilot_path else ()):
        print(line)


def configure_librarian(librarian_root, librarian_executable=None,
                        librarian_reader=None, librarian_selection=None,
                        audit=False, copilot_config=None, librarian_mcp_name=None):
    config = env_core.settings()
    explicit_mcp_name = validate_librarian_mcp_name(librarian_mcp_name)
    root = librarian_root.expanduser().resolve()
    executable = (root / ".venv/bin/librarian-mcp") if librarian_executable is None else librarian_executable
    selection = librarian_selection
    if selection is None and (root / "config/selection.local.json").is_file():
        selection = root / "config/selection.local.json"
    server, reader, root, selection, help_output = check_librarian_binding(
        None, executable, librarian_reader, root, selection)
    can_audit = librarian_supports_audit(help_output)
    if audit and not can_audit:
        raise RuntimeError(
            f"installed {server} lacks {' and '.join(AUDIT_FLAGS)}; reinstall the Librarian MCP "
            f"adapter from a checkout that includes the audit interface (the_librarian#9e3j), "
            "then rerun with --audit. Nothing was changed.")
    mcp_path = env_core.STATE / "pi/mcp.json"
    mcp, saved = env_core._load_mcp_config(mcp_path)
    mcp_server_name = detect_librarian_mcp_name(config, saved, explicit_mcp_name)
    ensure_available_librarian_mcp_name(mcp_server_name, saved, mcp_path)
    copilot_target = _prepare_copilot_librarian_target(copilot_config, explicit_mcp_name, mcp_server_name)
    updated_config = {
        **config,
        "librarian_executable": str(server),
        "librarian_reader": str(reader) if reader is not None else None,
        "librarian_root": str(root),
        "librarian_selection": str(selection) if selection is not None else None,
    }
    if explicit_mcp_name is not None:
        updated_config["librarian_mcp_name"] = explicit_mcp_name
    librarian_args = librarian_server_args(root, reader, selection, PI_AUDIT_LABEL if audit else None)
    previously_audited = "--audit-log" in (saved.get(mcp_server_name) or {}).get("args", [])
    if explicit_mcp_name is not None:
        for old_name, old_entry in list(saved.items()):
            if old_name != mcp_server_name and is_librarian_mcp_entry(old_name, old_entry):
                previously_audited = previously_audited or ("--audit-log" in (old_entry.get("args") or []))
                saved.pop(old_name, None)
    env_core.json_write(env_core.STATE / "environment.json", updated_config, replace=True)
    env_core.json_write(
        mcp_path,
        {
            **mcp,
            "mcpServers": {
                **saved,
                mcp_server_name: {
                    "command": str(server),
                    "args": librarian_args,
                    "exposure": "codemode",
                    "timeout": 60,
                },
            },
        },
        replace=True,
    )
    _write_copilot_librarian_mcp(copilot_target, server, root, reader, selection, audit)
    copilot_path = copilot_target[0] if copilot_target is not None else None
    _print_librarian_audit_status(root, audit, can_audit, previously_audited, copilot_path)

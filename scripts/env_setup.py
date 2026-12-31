"""Setup of the private environment: daemon and MCP configs, Forge launchers, provider and extensions."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib

import env_core
import usai
import librarian_binding


FORGE_MODEL_ENV = "ENGINEER_MODEL"

FORGE_CONTEXT_ENV = "ENGINEER_MODEL_CONTEXT_WINDOW"

FORGE_MAX_TOKENS_ENV = "ENGINEER_MODEL_MAX_TOKENS"

FORGE_TARGET_KEY_ENV = "KENN_FORGE_TARGET_KEY"

# LEGACY (migration only): the Forge launcher was `key = "pi"`, `label = "Pi (USAi)"`
# before it was renamed to the model profile below. Forge also defines a builtin
# raw `pi` target whenever `pi` is absent from [[agents]], so setup keeps a
# disabled `pi` entry. Nothing else should mention the legacy names.
LEGACY_FORGE_PI_KEY = "pi"

LEGACY_FORGE_PI_LABEL = "Pi (USAi)"

JIRA_REFINEMENT_TARGET = "pi-jira-refinement"

# LEGACY (migration only): the refinement profile's key and label before its rename.
LEGACY_JIRA_TARGET = "pi-jira-intake"

LEGACY_JIRA_LABEL = "Pi (Jira intake)"

# Managed Forge Pi launchers. `model` None launches the saved coder model
# (usai.json) with no --model argument; otherwise the profile pins that model.
FORGE_PI_PROFILES = (
    {"key": "pi-sonnet", "label": "Pi (Sonnet)", "model": None},
    {"key": "pi-argon", "label": "Pi (Gemini 4 Argon)", "model": usai.ARGON_MODEL},
    {"key": JIRA_REFINEMENT_TARGET, "label": "Pi (Jira refinement)", "model": usai.CARBON_MODEL},
)

FORGE_PI_PROFILE_KEYS = tuple(profile["key"] for profile in FORGE_PI_PROFILES)

MANAGED_LAUNCHER_KEYS = (LEGACY_FORGE_PI_KEY, LEGACY_JIRA_TARGET, *FORGE_PI_PROFILE_KEYS)

FORGE_DISABLED_BUILTINS = ("claude", "codex", "gemini", "opencode", "aider", LEGACY_FORGE_PI_KEY)


def _resolve_setup_forge_binary(forge_binary, without_dev_tools):
    if forge_binary is not None and without_dev_tools:
        raise RuntimeError("--forge-binary and --without-dev-tools contradict each other; pass one")
    if forge_binary is None and not without_dev_tools:
        try:
            saved_binary = json.loads(env_core.private_read(env_core.STATE / "environment.json")).get("forge_binary")
        except FileNotFoundError:
            saved_binary = None
        if saved_binary is None and env_core.dev_tool_markers():
            raise RuntimeError(
                "developer-tool services are installed here but no Forge binary is saved; pass "
                "--forge-binary PATH (<checkout>/forge/kenn-forge) to restore Kata and Forge in Pi, "
                "or --without-dev-tools to remove them")
        if saved_binary is not None:
            forge_binary = Path(saved_binary)
            if not forge_binary.is_file() or not os.access(forge_binary, os.R_OK):
                raise RuntimeError(f"saved Forge binary is missing: {forge_binary}; rerun setup with "
                                   "--forge-binary PATH, or --without-dev-tools to remove the developer tools")
    if forge_binary is not None:
        forge_binary = forge_binary.resolve()
        if not forge_binary.is_file() or not os.access(forge_binary, os.R_OK):
            raise RuntimeError(f"missing readable prerequisite: {forge_binary}")
    return forge_binary


def _build_environment_config(config_path, corpus, forge_binary, server, reader, root, selection,
                              librarian_executable, explicit_mcp_name, saved):
    pi = shutil.which("pi")
    if pi is None:
        raise RuntimeError(f"install Pi {env_core.PI_VERSION} before setup")
    config = {"pi_executable": str(Path(pi).resolve()), "pi_version": env_core.PI_VERSION}
    if forge_binary is not None:
        config = {"forge_binary": str(forge_binary), **config}
    if corpus is not None:
        config = {"corpus": str(corpus), **config}
    if env_core.PORT_OFFSET:
        config["port_offset"] = env_core.PORT_OFFSET
    env_core.check_unit_prefix(config_path)
    config["unit_prefix"] = env_core.UNIT_PREFIX
    if server is None and saved is not None:
        # A rerun that names no Librarian keeps the binding saved by an earlier setup.
        config.update({key: saved[key] for key in librarian_binding.LIBRARIAN_CONFIG_KEYS if key in saved})
    elif saved is not None and "librarian_mcp_name" in saved and explicit_mcp_name is None:
        config["librarian_mcp_name"] = saved["librarian_mcp_name"]
    if explicit_mcp_name is not None:
        config["librarian_mcp_name"] = explicit_mcp_name
    if librarian_executable is not None:
        config.update({
            "librarian_executable": str(server),
            "librarian_reader": str(reader) if reader is not None else None,
            "librarian_root": str(root),
            "librarian_selection": str(selection) if selection is not None else None,
        })
    return config


def _reconcile_saved_environment(config_path, saved, config):
    if saved is None:
        return
    # verify_pi() proved the saved executable now runs PI_VERSION, so an
    # older recorded pi_version and adding or removing the developer tools
    # are the only differences setup migrates.
    comparable, expected = dict(saved, pi_version=env_core.PI_VERSION), config
    if env_core.dev_tools_installed(saved) != env_core.dev_tools_installed(config):
        comparable, expected = ({key: value for key, value in item.items() if key != "forge_binary"}
                                for item in (comparable, config))
    if comparable != expected:
        raise RuntimeError(f"setup differs from saved paths/version/port offset; inspect {config_path} first")
    if saved.get("pi_version") != env_core.PI_VERSION:
        print(f"Migrating saved pi_version {saved.get('pi_version')!r} -> {env_core.PI_VERSION}")
    if env_core.dev_tools_installed(saved) != env_core.dev_tools_installed(config):
        print("Developer tools (Forge, Kata, roborev): "
              + ("added" if env_core.dev_tools_installed(config) else "removed from Pi's settings"))
    if saved != config:
        env_core.json_write(config_path, config, replace=True)


def _write_daemon_configs(wrapper):
    env_core.private_write(
        env_core.STATE / "forge/config.toml",
        f'host = "{env_core.LOOPBACK}"\nport = {env_core.FORGE_PORT}\n'
        f'[roborev]\nendpoint = "{env_core.loopback(env_core.ROBOREV_PORT)}"\ninit_managed_clones = false\n'
        f'[tmux]\ncommand = ["tmux", "-L", "{env_core.TMUX_LABEL}"]\n'
        f'[mcp]\nenabled = true\nhost = "{env_core.LOOPBACK}"\nport = {env_core.FORGE_MCP_PORT}\n'
        + forge_agents_toml(wrapper),
    )
    roborev_path = env_core.STATE / "roborev/config.toml"
    roborev_defaults = {
        "review_min_severity": "medium",
        "refine_min_severity": "medium",
        "fix_min_severity": "medium",
        "auto_close_passing_reviews": True,
    }
    defaults_toml = "".join(f"{key} = {json.dumps(value)}\n" for key, value in roborev_defaults.items())
    env_core.private_write(
        roborev_path,
        f'server_addr = "{env_core.loopback_address(env_core.ROBOREV_PORT)}"\nmax_workers = 1\ndefault_agent = "pi"\n'
        f'pi_cmd = {json.dumps(str(wrapper))}\n{defaults_toml}'
        f'[web]\nlisten = "{env_core.loopback_address(env_core.ROBOREV_WEB_PORT)}"\n',
    )
    # An existing file keeps its own values; only the missing defaults are added.
    raw = env_core.private_read(roborev_path)
    existing = tomllib.loads(raw)
    missing = "".join(f"{key} = {json.dumps(value)}\n"
                      for key, value in roborev_defaults.items() if key not in existing)
    if missing:
        env_core.private_write(roborev_path, missing + raw, replace=True)
    migrate_managed_launcher(env_core.STATE / "forge/config.toml", wrapper)
    migrate_managed_launcher(env_core.STATE / "roborev/config.toml", wrapper)
    migrate_forge_agents(env_core.STATE / "forge/config.toml", wrapper)
    env_core.private_write(
        env_core.STATE / "kata/config.toml",
        f'listen = "{env_core.loopback_address(env_core.KATA_PORT)}"\nactive_daemon = "local"\n'
        f'[[daemon]]\nname = "local"\nurl = "{env_core.KATA_URL}"\n',
    )


def _sync_setup_mcp_servers(mcp_path, forge_binary, server, root, reader, selection, mcp_server_name):
    servers = {} if forge_binary is None else env_core.dev_tool_mcp_servers(
        {env_core.KATA_MCP_SERVER: {"exposure": "direct", "timeout": 30},
         env_core.FORGE_MCP_SERVER: {"exposure": "direct", "timeout": 60}})
    if server is not None:
        servers[mcp_server_name] = {
            "command": str(server),
            "args": librarian_binding.librarian_server_args(root, reader, selection),
            "exposure": "codemode",
            "timeout": 60,
        }
    if not mcp_path.exists():
        env_core.json_write(mcp_path, {"mcpServers": servers})
        return
    mcp, saved = env_core._load_mcp_config(mcp_path)
    saved_librarian = saved.get(mcp_server_name)
    if saved_librarian is not None and server is not None:
        audited = {**servers[mcp_server_name],
                   "args": servers[mcp_server_name]["args"] + librarian_binding.audit_args(librarian_binding.PI_AUDIT_LABEL)}
        if saved_librarian not in (servers[mcp_server_name], audited):
            raise RuntimeError(f"saved Librarian binding differs; inspect {mcp_path} first")
    missing = {name: value for name, value in servers.items() if name not in saved}
    dropped = [] if forge_binary is not None else [name for name in env_core.DEV_TOOL_MCP_SERVERS if name in saved]
    if missing or dropped:
        kept = {name: value for name, value in saved.items() if name not in dropped}
        env_core.json_write(mcp_path, {**mcp, "mcpServers": {**kept, **missing}}, replace=True)


def setup(corpus, forge_binary, librarian_executable=None, librarian_reader=None,
          librarian_root=None, librarian_selection=None, librarian_mcp_name=None,
          without_dev_tools=False):
    """Create missing private settings; ``corpus=None`` installs without a Librarian binding.

    ``forge_binary=None`` keeps the developer tools (Forge, Kata and roborev) an earlier setup
    recorded, so a rerun that only rebinds a Librarian never drops them. A fresh install without
    them passes ``forge_binary=None``; removing them from an existing install needs
    ``without_dev_tools=True``.
    """
    explicit_mcp_name = librarian_binding.validate_librarian_mcp_name(librarian_mcp_name)
    forge_binary = _resolve_setup_forge_binary(forge_binary, without_dev_tools)
    if corpus is None and librarian_executable is None:
        server = reader = root = selection = None
    else:
        corpus = corpus.expanduser().resolve() if corpus is not None else None
        server, reader, root, selection, _ = librarian_binding.check_librarian_binding(
            corpus, librarian_executable, librarian_reader, librarian_root, librarian_selection)
    config_path = env_core.STATE / "environment.json"
    saved = json.loads(env_core.private_read(config_path)) if config_path.exists() else None
    mcp_path = env_core.STATE / "pi/mcp.json"
    existing_mcp = json.loads(env_core.private_read(mcp_path)) if mcp_path.exists() else None
    existing_mcp_servers = existing_mcp.get("mcpServers") if isinstance(existing_mcp, dict) else None
    mcp_server_name = librarian_binding.detect_librarian_mcp_name(saved, existing_mcp_servers, explicit_mcp_name)
    if server is not None:
        librarian_binding.ensure_available_librarian_mcp_name(mcp_server_name, existing_mcp_servers, mcp_path)
    config = _build_environment_config(
        config_path, corpus, forge_binary, server, reader, root, selection,
        librarian_executable, explicit_mcp_name, saved,
    )
    env_core.private_dir(env_core.STATE)
    for name in ("home", "runtime", "tmp", "logs", "secrets", "pi", "forge",
                 "roborev", "kata", "agentsview", "rtk"):
        env_core.private_dir(env_core.STATE / name)
    if without_dev_tools:
        env_core.json_write(env_core.STATE / env_core.DEV_TOOLS_REMOVED_MARKER, {"removed_by": "setup --without-dev-tools"}, replace=True)
    elif forge_binary is not None:
        (env_core.STATE / env_core.DEV_TOOLS_REMOVED_MARKER).unlink(missing_ok=True)
    env_core.seed_isolated_gitconfig(env_core.STATE / "home")
    env_core.verify_pi(config)
    _reconcile_saved_environment(config_path, saved, config)
    env_core.json_write(config_path, config)
    _write_daemon_configs(env_core.RUNTIME_ROOT / "scripts/pi-local.py")
    env_core.json_write(
        env_core.STATE / "pi/settings.json",
        {
            "defaultThinkingLevel": "off",
            "packages": [str(env_core.RUNTIME_ROOT / "superpowers")],
            "lastChangelogVersion": env_core.PI_VERSION,
            "subagents": usai.default_pi_subagents_settings(),
        },
    )
    _sync_setup_mcp_servers(mcp_path, forge_binary, server, root, reader, selection, mcp_server_name)
    env_core.private_write(env_core.STATE / "pi/AGENTS.md", env_core.CODER_CONTRACT.read_text(), replace=True)
    env_core.private_dir(env_core.STATE / "pi/extensions")
    env_core.install_forge_extension()
    print(f"Persistent local settings/data: {env_core.STATE}")
    print(f"Private USAi key destination: {usai.usai_key_path()}")
    print("Existing settings were preserved. No service or model request was started.")


def migrate_managed_launcher(path, wrapper):
    """Repoint a Pi launcher left in a deleted Forge worktree at the canonical wrapper.

    Only the managed launchers are touched: Forge agents ``pi-sonnet``/``pi-argon`` (and legacy ``pi``; first
    command element) and roborev's root ``pi_cmd``, and only when the value is a
    ``scripts/pi-local.py`` under the managed worktrees directory. The file is split
    into its TOML tables, each parsed on its own, and the stale string is replaced
    inside that table's source text, so comments, layout and any other agent that
    happens to share the path survive. The result must parse to the expected config
    or nothing is written.
    """
    if not path.exists():
        return
    raw = env_core.private_read(path)
    config = tomllib.loads(raw)
    managed = env_core.RUNTIME_ROOT / ".local/environment/forge/worktrees"

    def stale(value):
        candidate = Path(value) if isinstance(value, str) else None
        return (candidate is not None and candidate.is_relative_to(managed)
                and candidate.parts[-2:] == ("scripts", "pi-local.py")
                and str(candidate) != str(wrapper))

    def retarget(table_text, value):
        for quoted in (json.dumps(value), f"'{value}'"):
            if quoted in table_text:
                return table_text.replace(quoted, json.dumps(str(wrapper)), 1)
        return table_text

    expected = tomllib.loads(raw)
    for agent in expected.get("agents", []):
        command = agent.get("command")
        if agent.get("key") in MANAGED_LAUNCHER_KEYS and isinstance(command, list) and command and stale(command[0]):
            command[0] = str(wrapper)
    if stale(expected.get("pi_cmd")):
        expected["pi_cmd"] = str(wrapper)
    if expected == config:
        return
    tables = re.split(r"(?m)^(?=\s*\[)", raw)
    migrated = []
    for table in tables:
        parsed = tomllib.loads(table)
        is_agent = re.match(r"\s*\[\[agents\]\]", table) is not None
        agent = parsed["agents"][0] if is_agent else {}
        command = agent.get("command")
        value = None
        if (agent.get("key") in MANAGED_LAUNCHER_KEYS and isinstance(command, list)
                and command and stale(command[0])):
            value = command[0]
        elif not table.lstrip().startswith("[") and stale(parsed.get("pi_cmd")):
            value = parsed["pi_cmd"]
        migrated.append(retarget(table, value) if value else table)
    migrated = "".join(migrated)
    if tomllib.loads(migrated) == expected:
        env_core.private_write(path, migrated, replace=True)


def toml_value(value):
    """Render a TOML scalar, array or inline table made of str/bool/int/float values."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(str(key))} = {toml_value(item)}"
                                for key, item in value.items()) + " }"
    raise ValueError(f"cannot render {type(value).__name__} as TOML")


def toml_agent(agent):
    return "[[agents]]\n" + "".join(f"{key} = {toml_value(value)}\n" for key, value in agent.items())


def forge_profile_model(profile):
    """Return the model a managed Forge profile launches (the saved coder model when it pins none)."""
    if profile["model"]:
        return profile["model"]
    try:
        return json.loads(env_core.private_read(env_core.STATE / "usai.json"))["model"]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return usai.DEFAULT_CODER_MODEL


def forge_profile_env(profile):
    """Environment recorded in a managed Forge agent: its target key, model and resolved limits."""
    model = forge_profile_model(profile)
    env = {FORGE_TARGET_KEY_ENV: profile["key"], FORGE_MODEL_ENV: model}
    limits = usai.resolve_model_limits(model)
    for name, variable in (("contextWindow", FORGE_CONTEXT_ENV), ("maxTokens", FORGE_MAX_TOKENS_ENV)):
        if name in limits:
            env[variable] = str(limits[name])
    return env


def forge_profile_agent(profile, wrapper):
    command = [str(wrapper)] + (["--model", profile["model"]] if profile["model"] else [])
    return {"key": profile["key"], "label": profile["label"], "enabled": True,
            "command": command, "env": forge_profile_env(profile)}


def forge_agents_toml(wrapper):
    """Return the managed ``[[agents]]`` tables: the Pi profiles plus every disabled Forge builtin."""
    agents = [forge_profile_agent(profile, wrapper) for profile in FORGE_PI_PROFILES]
    agents += [{"key": key, "enabled": False} for key in FORGE_DISABLED_BUILTINS]
    return "".join(toml_agent(agent) for agent in agents)


def migrate_forge_agents(path, wrapper):
    """Bring an existing ``forge/config.toml`` to the managed Pi launcher layout in place.

    The legacy ``key = "pi"`` launcher (``LEGACY_FORGE_PI_KEY``, a ``pi-local.py`` command)
    becomes the ``pi-sonnet`` profile, ``pi-jira-intake`` becomes ``pi-jira-refinement``
    (either is disabled instead when its new profile already exists), builtin ``pi`` and
    the other Forge builtins are disabled when no agent defines them, missing managed profiles are added, and each
    managed profile's ``env`` records its target key, model and resolved context limits
    (other ``env`` entries and agent fields are kept). Only the affected ``[[agents]]``
    tables are rewritten; every other table, ``[[repos]]`` and ``[[kata_projects]]``
    included, keeps its text. Nothing is written unless the result parses to the
    expected configuration.
    """
    if not path.exists():
        return
    raw = env_core.private_read(path)
    config = tomllib.loads(raw)
    agents = config.get("agents", [])
    if not isinstance(agents, list) or not all(isinstance(agent, dict) for agent in agents):
        return
    profiles = {profile["key"]: profile for profile in FORGE_PI_PROFILES}
    profile_keys = {profile["key"] for profile in FORGE_PI_PROFILES}

    renames = {
        LEGACY_FORGE_PI_KEY: ("pi-sonnet", (None, LEGACY_FORGE_PI_LABEL, "Pi")),
        LEGACY_JIRA_TARGET: (JIRA_REFINEMENT_TARGET, (None, LEGACY_JIRA_LABEL)),
    }

    def legacy_launcher(agent):
        command = agent.get("command")
        # A disabled `pi` is the builtin switched off; a disabled Jira profile is the owner's choice to keep.
        return (agent.get("key") in renames
                and (agent["key"] != LEGACY_FORGE_PI_KEY or agent.get("enabled") is not False)
                and isinstance(command, list) and command and isinstance(command[0], str)
                and Path(command[0]).name == "pi-local.py")

    existing = {agent.get("key") for agent in agents}
    desired = []
    for agent in agents:
        agent = dict(agent)
        if legacy_launcher(agent):
            new_key, default_labels = renames[agent["key"]]
            if new_key in existing:
                agent = {"key": agent["key"], "enabled": False}
            else:
                agent["key"] = new_key
                if agent.get("label") in default_labels:
                    agent["label"] = profiles[new_key]["label"]
        if agent.get("key") in profile_keys:
            profile = profiles[agent["key"]]
            command = agent.get("command")
            if (profile["model"] and isinstance(command, list) and command
                    and isinstance(command[0], str) and Path(command[0]).name == "pi-local.py"):
                agent["command"] = [command[0], "--model", profile["model"]]
            env = agent.get("env") if isinstance(agent.get("env"), dict) else {}
            env = {key: value for key, value in env.items()
                   if key not in (FORGE_CONTEXT_ENV, FORGE_MAX_TOKENS_ENV)}
            agent["env"] = {**env, **forge_profile_env(profile)}
        desired.append(agent)
    present = {agent.get("key") for agent in desired}
    for profile in FORGE_PI_PROFILES:
        if profile["key"] not in present:
            desired.append(forge_profile_agent(profile, wrapper))
    for key in FORGE_DISABLED_BUILTINS:
        if key not in present:
            desired.append({"key": key, "enabled": False})
    if desired == agents:
        return
    expected = {**config, "agents": desired}
    changed = {id(original): agent for original, agent in zip(agents, desired) if original != agent}
    chunks = re.split(r"(?m)^(?=\s*\[)", raw)
    rendered = []
    index = -1
    for chunk in chunks:
        header = re.match(r"\s*(\[\[?[^\]]*\]\]?)", chunk)
        header = header.group(1) if header else ""
        if header == "[[agents]]":
            index += 1
            if index < len(agents) and id(agents[index]) in changed:
                chunk = toml_agent(changed[id(agents[index])])
        elif header.startswith("[agents.") and index >= 0 and index < len(agents) and id(agents[index]) in changed:
            chunk = ""
        rendered.append(chunk)
    migrated = "".join(rendered)
    for agent in desired[len(agents):]:
        migrated += ("" if migrated.endswith("\n") or not migrated else "\n") + toml_agent(agent)
    try:
        parsed = tomllib.loads(migrated)
    except tomllib.TOMLDecodeError:
        return
    if parsed == expected:
        env_core.private_write(path, migrated, replace=True)


def sync_roborev_review_model(review_model):
    roborev_path = env_core.STATE / "roborev/config.toml"
    if not roborev_path.exists():
        return
    raw = env_core.private_read(roborev_path)
    tomllib.loads(raw)
    lines = raw.splitlines()
    top_lines = []
    section_lines = []
    in_section = False
    for line in lines:
        stripped = line.strip()
        if not in_section and stripped.startswith("[") and stripped.endswith("]"):
            in_section = True
        if in_section:
            section_lines.append(line)
            continue
        key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
        if key in ("default_model", "review_model"):
            continue
        top_lines.append(line)
    if review_model is not None:
        top_lines.append(f"default_model = {json.dumps(review_model)}")
        top_lines.append(f"review_model = {json.dumps(review_model)}")
    rendered = "\n".join([*top_lines, *section_lines]) + "\n"
    tomllib.loads(rendered)
    env_core.private_write(roborev_path, rendered, replace=True)


def configure_provider(base_url, model, api, *, review_model=None):
    env_core.settings()
    base_url = usai.validate_base_url(base_url)
    model = usai.normalize_usai_model(model)
    if review_model is not None:
        model, review_model = usai.validate_paired_models(model, review_model)
    path = env_core.STATE / "pi/models.json"
    catalog_limits = usai.load_usai_model_limits()
    models = json.loads(env_core.private_read(path)) if path.exists() else {}
    providers = models.setdefault("providers", {})
    provider = providers.setdefault("usai", {})
    provider.update({"baseUrl": base_url, "api": api, "apiKey": usai.usai_key_command()})
    entries = [
        entry for entry in provider.setdefault("models", [])
        if not (isinstance(entry, dict) and entry.get("id") in usai.USAI_EMBEDDING_MODELS)
    ]
    provider["models"] = entries
    required_models = [model]
    if review_model is not None and review_model not in required_models:
        required_models.append(review_model)
    for catalog_model in usai.discovered_usai_chat_models():
        if catalog_model not in required_models:
            required_models.append(catalog_model)
    for required_model in required_models:
        if not any(entry.get("id") == required_model for entry in entries):
            entries.append({"id": required_model, "compat": {"supportsDeveloperRole": False}})
    for entry in entries:
        if isinstance(entry, dict) and entry.get("id"):
            compat = entry.get("compat")
            entry["compat"] = {**(compat if isinstance(compat, dict) else {}), "supportsDeveloperRole": False}
            entry.update(usai.resolve_model_limits(entry["id"], catalog_limits))
    env_core.json_write(path, models, replace=True)
    usai.warn_models_without_context_window([entry["id"] for entry in entries if entry.get("id")], catalog_limits)
    settings_path = env_core.STATE / "pi/settings.json"
    pi_settings = json.loads(env_core.private_read(settings_path)) if settings_path.exists() else {}
    pi_settings.update({"defaultProvider": "usai", "defaultModel": model})
    pi_settings["subagents"] = usai.merge_pi_subagents_settings(
        pi_settings.get("subagents"), review_model=review_model,
    )
    env_core.json_write(settings_path, pi_settings, replace=True)
    usai_state = {"model": model}
    if review_model is not None:
        usai_state["review_model"] = review_model
    env_core.json_write(env_core.STATE / "usai.json", usai_state, replace=True)
    sync_roborev_review_model(review_model)
    migrate_forge_agents(env_core.STATE / "forge/config.toml", env_core.RUNTIME_ROOT / "scripts/pi-local.py")
    print("USAi provider configured without storing a key in model settings. No model call was made.")


def npm_package_name(spec):
    """Return the npm package of an `npm:name@version` Pi package spec, else None."""
    if not isinstance(spec, str) or not spec.startswith("npm:"):
        return None
    name = spec[len("npm:"):]
    return name.rsplit("@", 1)[0] if "@" in name[1:] else name


def install_pi_extensions():
    executable = env_core.verify_pi(env_core.settings())
    path = env_core.STATE / "pi/settings.json"
    env_core.private_read(path)
    env_core.private_write(env_core.STATE / "pi/AGENTS.md", env_core.CODER_CONTRACT.read_text(), replace=True)
    env_core.private_dir(env_core.STATE / "pi/extensions")
    env_core.install_forge_extension()
    for extension in env_core.PI_EXTENSIONS:
        subprocess.run(
            [executable, "install", extension],
            cwd=env_core.STATE / "home", env=env_core.base_environment(), check=True, timeout=180,
        )
        config = json.loads(env_core.private_read(path))
        if extension not in config.get("packages", []):
            raise RuntimeError(f"Pi did not save {extension} in the isolated profile")
    config = json.loads(env_core.private_read(path))
    if "packages" in config and isinstance(config["packages"], list):
        pinned = {npm_package_name(extension): extension for extension in env_core.PI_EXTENSIONS}
        config["packages"] = [
            pkg for pkg in config["packages"]
            if pinned.get(npm_package_name(pkg), pkg) == pkg
        ]
    config["subagents"] = usai.merge_pi_subagents_settings(config.get("subagents"))
    env_core.json_write(path, config, replace=True)
    if not env_core.dev_tools_installed():
        print(f"Installed {', '.join(env_core.PI_EXTENSIONS)} in the isolated Pi profile; no model request was made.")
        return
    # Kata's native attention adapter only: AGENTS policy already carries the
    # Kata contract, so the adapter's prompt contract is removed.
    kata = str(env_core.RUNTIME_ROOT / "kata/kata")
    for command in ([kata, "agent-hook", "install", "pi", "--executable", kata],
                    [kata, "agent-hook", "uninstall", "pi", "--contract-only"]):
        subprocess.run(command, cwd=env_core.STATE / "home", env=env_core.base_environment(), check=True,
                       timeout=60, stdout=subprocess.DEVNULL)
    env_core.private_dir(env_core.STATE / "pi/extensions")
    print(f"Installed {', '.join(env_core.PI_EXTENSIONS)} and Kata Pi attention in the isolated Pi profile; no model request was made.")

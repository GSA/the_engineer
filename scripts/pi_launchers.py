"""Launch wrappers for Pi, the GitHub CLI and the private terminal."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

import env_core
import usai
import env_setup


PI_PASSTHROUGH_SUBCOMMANDS = frozenset({"mcp", "list", "config", "install", "remove", "update"})


def forge_override(cwd):
    """Read a Forge workspace's ``AGENTS.override.md``: its workspace ID and, for a Kata task, its ref."""
    facts = {"workspace": "", "kata_ref": ""}
    try:
        text = (Path(cwd) / "AGENTS.override.md").read_text()
    except OSError:
        return facts
    match = re.search(r"Workspace ID:\s*([0-9a-f]+)", text)
    facts["workspace"] = match.group(1) if match else ""
    section = text.partition("## Source Item\n")[2].partition("\n## ")[0]
    if "\n- Source kind: Kata task\n" in "\n" + section:
        match = re.search(r"^- Qualified ID: ([A-Za-z0-9][A-Za-z0-9_.-]*#[A-Za-z0-9]+)$", section, re.M)
        facts["kata_ref"] = match.group(1) if match else ""
    return facts


def forge_kata_ref(cwd):
    """Return the tracked Kata ref from a Forge Kata workspace's override file."""
    return forge_override(cwd)["kata_ref"]


def launch_model_limits(model, environ):
    """Return the limits to launch ``model`` with: the Forge profile env, never above the tracked limits.

    ``ENGINEER_MODEL_CONTEXT_WINDOW`` and ``ENGINEER_MODEL_MAX_TOKENS`` come from the
    managed Forge ``[[agents]]`` entry. They apply only to the model named by
    ``ENGINEER_MODEL`` (when set), must be positive integers with ``maxTokens`` below
    ``contextWindow``, and are clamped to ``resolve_model_limits()``. Invalid values
    raise; with none set the tracked limits are returned unchanged.
    """
    tracked = usai.resolve_model_limits(model)
    raw = {name: environ.get(variable, "").strip() for name, variable in
           (("contextWindow", env_setup.FORGE_CONTEXT_ENV), ("maxTokens", env_setup.FORGE_MAX_TOKENS_ENV))}
    pinned = environ.get(env_setup.FORGE_MODEL_ENV, "").strip()
    if not any(raw.values()) or (pinned and pinned != model):
        return tracked
    try:
        wanted = {name: int(value) for name, value in raw.items() if value}
    except ValueError:
        raise RuntimeError(f"{env_setup.FORGE_CONTEXT_ENV} and {env_setup.FORGE_MAX_TOKENS_ENV} must be positive integers") from None
    if any(value <= 0 for value in wanted.values()):
        raise RuntimeError(f"{env_setup.FORGE_CONTEXT_ENV} and {env_setup.FORGE_MAX_TOKENS_ENV} must be positive integers")
    # An output-only limit (no context window anywhere) keeps Pi's default window.
    merged = {**tracked, **{name: min(value, tracked[name]) if name in tracked else value
                            for name, value in wanted.items()}}
    if "contextWindow" in merged and merged.get("maxTokens", 0) >= merged["contextWindow"]:
        raise RuntimeError(f"{env_setup.FORGE_MAX_TOKENS_ENV} must be below {env_setup.FORGE_CONTEXT_ENV}")
    return merged


def workspace_tmp_environment(shared_tmp, runtime_session_key):
    """Return ``TMPDIR``/``TMP``/``TEMP`` for a private scratch directory of one Forge workspace.

    Forge's runtime session key is ``<workspace id>_<session id>``; the directory is named for the
    workspace id so every session of a workspace shares scratch and no other workspace does
    (the_engineer#2g7x). An unusable key yields no override.
    """
    workspace = re.match(r"[A-Za-z0-9]+", runtime_session_key.strip())
    if not workspace:
        return {}
    directory = Path(shared_tmp) / f"workspace-{workspace.group(0)[:64]}"
    env_core.private_dir(directory)
    return {name: str(directory) for name in ("TMPDIR", "TMP", "TEMP")}


PI_SAVED_MODEL_ERROR = "the local agent uses the saved USAi model; configure-provider to change it"


def _consume_flag_value(args, index, flag):
    """If ``args[index]`` matches ``--flag`` or ``--flag=val``, return ``(val, next_index)``."""
    arg = args[index]
    if arg == flag:
        if index + 1 >= len(args):
            raise RuntimeError(PI_SAVED_MODEL_ERROR)
        return args[index + 1], index + 2
    prefix = flag + "="
    if arg.startswith(prefix):
        return arg[len(prefix):], index + 1
    return None, index


def _parse_pi_launch_args(args):
    requested_model = None
    cleaned_args = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--api-key" or arg.startswith("--api-key="):
            raise RuntimeError(PI_SAVED_MODEL_ERROR)
        provider_val, next_index = _consume_flag_value(args, index, "--provider")
        if next_index != index:
            if provider_val != "usai":
                raise RuntimeError(PI_SAVED_MODEL_ERROR)
            index = next_index
            continue
        model_val, next_index = _consume_flag_value(args, index, "--model")
        if next_index != index:
            candidate = model_val.strip().removeprefix("usai/")
            if not candidate:
                raise RuntimeError(PI_SAVED_MODEL_ERROR)
            requested_model = candidate
            index = next_index
            continue
        cleaned_args.append(arg)
        index += 1
    return requested_model, cleaned_args


def _resolve_and_sync_pi_model(requested_model):
    if requested_model is not None and not (env_core.STATE / "usai.json").exists():
        raise RuntimeError(PI_SAVED_MODEL_ERROR)
    try:
        usai_cfg = json.loads(env_core.private_read(env_core.STATE / "usai.json"))
        default_model = usai_cfg["model"]
        review_model = usai_cfg.get("review_model")
        if review_model is not None:
            usai.validate_paired_models(default_model, review_model)
        allowed_models = {
            default_model,
            *(profile["model"] for profile in env_setup.FORGE_PI_PROFILES if profile["model"]),
        }
        if review_model is not None:
            allowed_models.add(review_model)
        if requested_model is not None and requested_model not in allowed_models:
            raise RuntimeError(PI_SAVED_MODEL_ERROR)
        model = requested_model or default_model
        models = json.loads(env_core.private_read(env_core.STATE / "pi/models.json"))
        provider = models.get("providers", {}).get("usai", {})
        entry = next((item for item in provider.get("models", []) if item.get("id") == model), None)
        if entry is None:
            raise RuntimeError(
                "saved USAi model is missing from pi/models.json; restore its verified model "
                "entry or explicitly configure-provider before launching; no custom-model fallback"
            )
        usai.load_usai_key()  # fail early; the key itself is never placed in the Pi environment
        dirty = False
        if provider.get("apiKey") != usai.usai_key_command():
            # Older installs used a ${USAI_API_KEY} placeholder that needed the key in Pi's environment.
            provider["apiKey"] = usai.usai_key_command()
            dirty = True
        limits = launch_model_limits(model, os.environ)
        if limits and any(entry.get(name) != value for name, value in limits.items()):
            entry.update(limits)
            dirty = True
        if dirty:
            env_core.json_write(env_core.STATE / "pi/models.json", models, replace=True)
        return model
    except FileNotFoundError as error:
        raise RuntimeError("USAi is not ready: run configure-provider and set-key; no provider fallback") from error


def pi_launch(args):
    config = env_core.settings()
    env_core.seed_isolated_gitconfig(env_core.STATE / "home")
    executable = env_core.verify_pi(config)
    env = env_core.base_environment()
    for forge_var in ("KENN_FORGE_RUNTIME_SESSION_KEY", "KENN_FORGE_API_URL", env_setup.FORGE_TARGET_KEY_ENV):
        value = os.environ.get(forge_var, "").strip()
        if value:
            env[forge_var] = value
    if env.get("KENN_FORGE_RUNTIME_SESSION_KEY"):
        env.update(workspace_tmp_environment(env_core.STATE / "tmp", env["KENN_FORGE_RUNTIME_SESSION_KEY"]))
    # Kata's native Pi attention adapter tracks the issue named by KATA_REF.
    kata_ref = os.environ.get("KATA_REF", "").strip() or forge_kata_ref(Path.cwd())
    if kata_ref:
        env["KATA_REF"] = kata_ref
    if args and (args[0] in PI_PASSTHROUGH_SUBCOMMANDS or args == ["--version"] or args == ["--help"]):
        return [executable, *args], env
    requested_model, cleaned_args = _parse_pi_launch_args(args)
    model = _resolve_and_sync_pi_model(requested_model)
    if env.get(env_setup.FORGE_TARGET_KEY_ENV) == env_setup.JIRA_REFINEMENT_TARGET:
        env["KATA_AUTHOR"] = env_setup.JIRA_REFINEMENT_TARGET
        env["JIRA_COLLECTOR_BUCKET"] = str((env_core.STATE / "forge/jira-collector-bucket").resolve())
        cleaned_args = [*REVIEW_ISOLATION_FLAGS, "--append-system-prompt",
                        str(env_core.RUNTIME_ROOT / "context/jira-intake.md"), *cleaned_args]
    elif "--json-schema" in cleaned_args:
        cleaned_args = structured_review_args(cleaned_args)
    return [executable, "--provider", "usai", "--model", model, *cleaned_args], env


# Roborev's structured review is independent and read-only: it must not inherit
# coder policy from AGENTS files, the Forge workspace extension or Superpowers.
REVIEW_ISOLATION_FLAGS = ("--no-context-files", "--no-extensions", "--no-skills",
                          "--no-prompt-templates", "--no-mcp")


def structured_review_args(args):
    """Isolate a structured review, loading only the local schema extension."""
    schema_extension = str(env_core.PI_REVIEW_EXTENSION_PATH)
    legacy_npm_path = str(env_core.STATE / "pi/npm/node_modules/@nqbao/pi-json-schema")
    redundant_extensions = {
        env_core.PI_REVIEW_EXTENSION,
        env_core.LEGACY_PI_REVIEW_EXTENSION,
        schema_extension,
        legacy_npm_path,
    }
    kept = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("--extension", "-e") and index + 1 < len(args) and \
                args[index + 1] in redundant_extensions:
            index += 2
            continue
        if arg not in REVIEW_ISOLATION_FLAGS:
            kept.append(arg)
        index += 1
    return [*REVIEW_ISOLATION_FLAGS, "--extension", schema_extension, *kept]


def github_cli_launch(args):
    env_core.settings()
    env_core.private_dir(env_core.STATE / "gh")
    env_core.require_executable(env_core.GH_BINARY, "GitHub CLI is missing; run scripts/bootstrap-toolchains.sh")
    env = env_core.base_environment()
    env.pop("GH_PROMPT_DISABLED")
    return [str(env_core.GH_BINARY), *args], env


def exec_launcher(launch, *args):
    """Replace this process with ``launch(*args)``'s ``(command, environment)``, or exit 1 with ``ERROR:``."""
    try:
        os.umask(0o077)
        command, environment = launch(*args)
        os.execve(command[0], command, environment)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)


def terminal_launch(action, name="engineer"):
    if action not in ("open", "list", "stop"):
        raise RuntimeError("terminal action must be open, list or stop")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", name):
        raise RuntimeError("session names must be 1-48 letters, digits, hyphens or underscores")
    env_core.settings()
    binary = shutil.which("tmux")
    if not binary:
        raise RuntimeError("tmux is missing; install it before using the terminal launcher")
    directory = env_core.STATE / "runtime/terminal"
    env_core.private_dir(directory.parent)
    env_core.private_dir(directory)
    endpoint = directory / "tmux.sock"
    if endpoint.exists() or endpoint.is_symlink():
        info = endpoint.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"expected an owned tmux socket: {endpoint}")
    command = [
        binary, "-S", str(endpoint), "-f", str(env_core.ROOT / "scripts/terminal.tmux.conf"),
    ]
    if action == "open":
        command += ["new-session", "-A", "-s", name, "-c", str(env_core.ROOT)]
    elif action == "list":
        command += [
            "list-sessions", "-F",
            "#{session_name}: #{session_windows} windows (#{session_attached} attached)",
        ]
    else:
        command += ["kill-session", "-t", f"={name}"]
    environment = env_core.base_environment()
    # Copilot retains its existing authentication and session storage, unlike private Pi.
    home = Path.home()
    environment["HOME"] = str(home)
    for variable, default in (
        ("XDG_CONFIG_HOME", home / ".config"),
        ("XDG_DATA_HOME", home / ".local/share"),
        ("XDG_CACHE_HOME", home / ".cache"),
    ):
        environment[variable] = os.environ.get(variable, str(default))
    return command, environment

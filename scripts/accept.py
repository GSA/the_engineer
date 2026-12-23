"""Read-only host acceptance and Pi policy verification."""

import json
import os
from pathlib import Path
import subprocess
import sys

import env_core
import usai
import librarian_binding
import pi_launchers
import repo_init
import services


def accept_command_output(name):
    """Read-only probes used by accept; isolated so tests can replace them."""
    if name == "submodule":
        command, env = ["git", "-C", str(env_core.RUNTIME_ROOT), "submodule", "status"], None
    else:
        command, env = [env_core.verify_pi(env_core.settings(create=False)), "mcp", "list"], env_core.base_environment()
    return subprocess.run(command, env=env, cwd=env_core.RUNTIME_ROOT, text=True, capture_output=True,
                          check=True, timeout=180).stdout


def accept_binaries():
    config = env_core.settings(create=False)
    binaries = (env_core.RUNTIME_ROOT / "agentsview/agentsview", env_core.GH_BINARY)
    if env_core.dev_tools_installed(config):
        binaries = (env_core.RUNTIME_ROOT / "kata/kata", env_core.RUNTIME_ROOT / "roborev/bin/roborev",
                    env_core.RUNTIME_ROOT / "agentsview/agentsview", Path(config["forge_binary"]), env_core.GH_BINARY)
    return [str(path) for path in binaries if not env_core.is_executable_file(path)]


def accept_repo(repo):
    repo = repo.expanduser().resolve()
    if not any(Path(project["local_path"]).resolve() == repo
               for project in services.api("GET", "/projects")["projects"]):
        raise RuntimeError(f"not registered with Forge; run register {repo}")
    hook = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute",
                           "--git-path", "hooks/post-commit"],
                          text=True, capture_output=True, check=True, timeout=15).stdout.strip()
    hook = Path(hook)
    if not os.access(hook, os.X_OK) or "roborev" not in hook.read_text(errors="replace"):
        raise RuntimeError("post-commit hook does not run roborev; run roborev init --no-daemon")
    if not repo_init.is_installed(repo):
        raise RuntimeError("protected-branch push guard missing; run "
                           f"{local_env_command()} init-repo {repo}")


def repo_init_module():
    """The repo_init module, for callers that reach it through the `local_env` facade."""
    return repo_init


def native_links(home):
    """The (link, target) pairs setup creates in the home directory."""
    return ((home / ".local/bin/kata", env_core.RUNTIME_ROOT / "kata/kata"),
            (home / ".local/bin/roborev", env_core.RUNTIME_ROOT / "roborev/bin/roborev"),
            (home / ".roborev", env_core.STATE / "roborev"))


def github_signed_in():
    """True when the private GitHub CLI state records a github.com login; a missing file is False."""
    try:
        hosts = env_core.private_read(env_core.STATE / "gh/hosts.yml")
    except FileNotFoundError:
        return False
    return any(line.rstrip() == "github.com:" for line in hosts.splitlines())


def local_env_command():
    return f"{sys.executable} {env_core.RUNTIME_ROOT / 'scripts/local_env.py'}"


def check_native_links(home):
    for link, target in native_links(home):
        if not link.is_symlink() or link.resolve() != target.resolve():
            raise RuntimeError(f"{link} must link to {target}; rerun dist/install.sh")


def check_pi_extensions():
    packages = json.loads(env_core.private_read(env_core.STATE / "pi/settings.json")).get("packages", [])
    missing = [name for name in env_core.PI_EXTENSIONS if name not in packages]
    if missing:
        raise RuntimeError(f"missing {', '.join(missing)}; run {local_env_command()} install-pi-extensions")
    if not env_core.PI_REVIEW_EXTENSION_PATH.is_file():
        raise RuntimeError(f"missing {env_core.PI_REVIEW_EXTENSION_PATH}")


def check_binaries():
    missing = accept_binaries()
    if missing:
        raise RuntimeError(f"missing executables {', '.join(missing)}; rerun dist/install.sh")


def check_submodules():
    drift = [line.split()[1] for line in accept_command_output("submodule").splitlines()
             if line and line[0] != " "]
    if drift:
        raise RuntimeError(f"not at pinned gitlinks: {', '.join(drift)}; "
                           "run scripts/bootstrap-sources.sh after preserving local changes")


def check_mcp(dev_tools):
    servers = json.loads(env_core.private_read(env_core.STATE / "pi/mcp.json"))["mcpServers"]
    output = accept_command_output("mcp")
    absent = [name for name in env_core.DEV_TOOL_MCP_SERVERS if name not in servers and dev_tools]
    if absent:
        raise RuntimeError(f"not configured: {', '.join(absent)}; rerun {local_env_command()} setup")
    if not servers:
        return
    missing = [name for name in servers if f"{name}: connected" not in output]
    if missing:
        raise RuntimeError(f"not connected: {', '.join(missing)}; "
                           "inspect scripts/pi-local.py mcp list")


def check_provider():
    try:
        model = json.loads(env_core.private_read(env_core.STATE / "usai.json"))["model"]
        entries = json.loads(env_core.private_read(env_core.STATE / "pi/models.json"))["providers"]["usai"]["models"]
    except (FileNotFoundError, KeyError, TypeError) as error:
        raise RuntimeError(f"run {local_env_command()} configure-provider") from error
    if not any(isinstance(entry, dict) and entry.get("id") == model for entry in entries):
        raise RuntimeError(f"saved model is missing from pi/models.json; run {local_env_command()} configure-provider")


def check_key():
    try:
        usai.validate_key(env_core.private_read(usai.usai_key_path()))
    except UnicodeError:
        raise RuntimeError("USAi key file must contain a UTF-8 token; its value was not logged") from None
    except FileNotFoundError:
        raise RuntimeError(f"no private key; run {local_env_command()} set-key") from None


def check_github():
    if not github_signed_in():
        raise RuntimeError(f"no GitHub login; run {env_core.RUNTIME_ROOT / 'scripts/gh-local.py'} auth login "
                           "--hostname github.com --web --git-protocol https --insecure-storage")


def check_pi():
    config = env_core.settings(create=False)
    env_core.verify_pi(config)
    if config.get("pi_version") != env_core.PI_VERSION:
        raise RuntimeError(f"saved pi_version differs from {env_core.PI_VERSION}; rerun setup")


def check_dev_tools_config():
    if env_core.dev_tools_installed(env_core.settings(create=False)):
        return
    markers = env_core.dev_tool_markers()
    if markers:
        raise RuntimeError(
            f"{', '.join(markers)} exist but environment.json records no Forge binary, so Pi "
            f"has no kata or kenn-forge tools; run {local_env_command()} setup --forge-binary "
            f"{env_core.RUNTIME_ROOT / 'forge/kenn-forge'}")


def host_checks(home, repos, dev_tools):
    """(name, check) in report order; a check raises RuntimeError (or OSError and the like) to fail."""
    return [("pi", check_pi), ("dev-tools-config", check_dev_tools_config),
            ("pi-extensions", check_pi_extensions), ("binaries", check_binaries),
            ("submodules", check_submodules),
            *((("native-links", lambda: check_native_links(home)),) if dev_tools else ()),
            ("mcp", lambda: check_mcp(dev_tools)),
            *((f"service:{name}", lambda name=name: services.managed_service(name, required=True))
              for name in (env_core.SERVICES if dev_tools else ("agentsview",))),
            ("usai-provider", check_provider), ("usai-key", check_key),
            *((("github-login", check_github),) if dev_tools else ()),
            *((f"repo:{Path(repo).expanduser().resolve()}", lambda repo=repo: accept_repo(Path(repo)))
              for repo in (repos if dev_tools else ()))]


def report_optional_components(dev_tools):
    """Print the SKIP lines for developer tools, GitHub login and Librarian when they are not installed."""
    if not dev_tools:
        print("SKIP developer tools: Forge, Kata and roborev were not installed (optional)")
        try:
            check_github()
        except RuntimeError:
            print("SKIP github-login: optional without the developer tools")
        else:
            print("PASS github-login")
    try:
        mcp_servers = json.loads(env_core.private_read(env_core.STATE / "pi/mcp.json"))["mcpServers"]
        librarian_bound = any(librarian_binding.is_librarian_mcp_entry(name, entry) for name, entry in mcp_servers.items())
    except (OSError, ValueError, KeyError, TypeError):
        librarian_bound = True
    if not librarian_bound:
        print("SKIP librarian: optional; bind later with configure-librarian --librarian-root PATH")


def accept(home=None, repos=()):
    """Read-only fresh-host acceptance: report each check, never print secret values."""
    home = Path.home() if home is None else Path(home)
    try:
        dev_tools = env_core.dev_tools_installed(env_core.settings(create=False))
    except (OSError, ValueError, RuntimeError):
        dev_tools = True
    checks = host_checks(home, repos, dev_tools)
    failures = []
    report_optional_components(dev_tools)
    for name, check in checks:
        try:
            check()
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            failures.append(name)
            print(f"FAIL {name}: {error}", flush=True)
        else:
            print(f"PASS {name}", flush=True)
    print(f"Acceptance: {len(checks) - len(failures)}/{len(checks)} checks passed; "
          "no model call, service change or credential output was made.")
    return failures


POLICY_PROBE = env_core.ROOT / "scripts/pi-policy-probe.ts"

REVIEW_PROBE_ARGS = ("--mode", "json", "--json-schema", '{"type":"object"}', "--json-output",
                     os.devnull, "--json-fallback", "none", "--tools", "read,grep,find,ls,json_output")


def policy_probe(cwd, extra=()):
    """Report the policy Pi loads at cwd; the probe exits before any model request."""
    command, env = pi_launchers.pi_launch(["--no-session", *extra, "--extension", str(POLICY_PROBE), "-p", "probe"])
    output = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True,
                            timeout=180).stdout
    for line in output.splitlines():
        if line.startswith("PI_POLICY_PROBE "):
            return json.loads(line.removeprefix("PI_POLICY_PROBE "))
    raise RuntimeError("policy probe did not report; inspect scripts/pi-local.py startup")


def policy_failures(surface, report, cwd):
    """Compare one probe report with the expected loaded policy for its surface."""
    private = str(env_core.STATE / "pi/AGENTS.md")
    override = str(Path(cwd) / "AGENTS.override.md")
    files, sections = report["context_files"], report["sections"]
    if surface == "review":
        loaded = [*files, *report["skills"]]
        loaded += ["forge_workspace"] if "forge_workspace" in sections else []
        loaded += ["Superpowers bootstrap"] if report["superpowers_bootstrap"] else []
        return [f"review inherits {item}" for item in loaded]
    failures = []
    if not report["superpowers_bootstrap"] or "using-superpowers" not in report["skills"]:
        failures.append("Superpowers is not loaded")
    if not Path(private).is_file():
        failures.append(f"private Pi coder contract {private} is missing")
    elif private not in files:
        failures.append("private Pi AGENTS.md is not loaded")
    if Path(private).is_file() and Path(private).read_text() != env_core.CODER_CONTRACT.read_text():
        failures.append("private Pi coder contract differs from scripts/pi-coder-contract.md; rerun setup")
    if surface == "forge":
        if override not in files:
            failures.append("AGENTS.override.md is not loaded")
        if "forge_workspace" not in sections:
            failures.append("Forge workspace policy section is missing")
    elif "forge_workspace" in sections:
        failures.append("Forge workspace policy loads outside a Forge workspace")
    return failures


def verify_pi_policy(cwd):
    """Probe coder and roborev review policy at cwd without a model request."""
    cwd = Path(cwd).expanduser().resolve()
    coder = "forge" if (cwd / "AGENTS.override.md").is_file() else "private"
    failures = []
    for surface, extra in ((coder, ()), ("review", REVIEW_PROBE_ARGS)):
        report = policy_probe(cwd, extra)
        problems = policy_failures(surface, report, cwd)
        failures += problems
        print(f"{'FAIL' if problems else 'PASS'} {surface}: context={report['context_files']} "
              f"skills={len(report['skills'])} bootstrap={report['superpowers_bootstrap']} "
              f"forge_workspace={'forge_workspace' in report['sections']}", flush=True)
        for problem in problems:
            print(f"  - {problem}", flush=True)
    print("Policy probe made no model call.")
    return failures

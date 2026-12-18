"""Read-only acceptance, Pi policy and handoff verification, and repository initialization."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

import env_core
import usai
import librarian_binding
import pi_launchers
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
    if not repo_init_module().is_installed(repo):
        raise RuntimeError("protected-branch push guard missing; run "
                           f"{sys.executable} {env_core.RUNTIME_ROOT / 'scripts/local_env.py'} init-repo {repo}")


def repo_init_module():
    """Import scripts/repo_init.py even when this file was loaded by path from elsewhere."""
    scripts = str(Path(__file__).resolve().parent)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import repo_init
    return repo_init


def run_native(command, repo, label):
    """Run a native CLI in a repo with the managed environment; return stderr+stdout on success."""
    result = subprocess.run(command, cwd=repo, env=env_core.base_environment(), text=True,
                            capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f"{label} failed (exit {result.returncode}): "
                           f"{(result.stderr or result.stdout).strip()}")
    return result.stdout + result.stderr


def init_repo_services():
    """Real service bindings for repo_init.init_repo; tests replace them with fakes."""
    module = repo_init_module()

    def forge_up():
        try:
            if services.forge_probe() is None:
                raise module.ServiceUnavailable(f"Forge is not answering on {env_core.loopback_address(env_core.FORGE_PORT)}")
        except urllib.error.URLError as error:
            raise module.ServiceUnavailable(f"Forge is unreachable: {error}") from error

    def register(repo):
        env_core.settings()
        forge_up()
        try:
            if any(Path(project["local_path"]).resolve() == repo for project in services.api("GET", "/projects")["projects"]):
                return "SKIP", "already registered with Forge"
            with contextlib.redirect_stdout(io.StringIO()):
                services.register_project(repo)
        except urllib.error.URLError as error:
            raise module.ServiceUnavailable(f"Forge is unreachable: {error}") from error
        return "OK", "registered with Forge"

    def roborev_init(repo):
        binary = env_core.roborev_binary()
        env_core.require_executable(binary, f"missing executable roborev binary: {binary}")
        run_native([str(binary), "init", "--no-daemon", "--binary", str(binary)], repo, "roborev init")

    def kata_init(repo, project):
        binary = env_core.RUNTIME_ROOT / "kata/kata"
        if not os.access(binary, os.X_OK):
            raise RuntimeError(f"missing executable kata binary: {binary}")
        try:
            run_native([str(binary), "init", "--project", project], repo, "kata init")
        except RuntimeError as error:
            if "unavailable" in str(error):
                raise module.ServiceUnavailable("Kata daemon is not reachable") from error
            raise

    def kata_mapping(project):
        forge_up()
        try:
            listing = handoff_get("forge", "/kata/project-mappings")
        except urllib.error.URLError as error:
            raise module.ServiceUnavailable(f"Forge could not read Kata project mappings: {error}") from error
        item = next((item for item in listing["projects"] if item["project_name"] == project), None)
        if item is None:
            return "", ""
        return item["status"], ((item.get("repo") or {}).get("repo_path") or "").lower()

    return module.InitServices(
        command=f"{sys.executable} {env_core.RUNTIME_ROOT / 'scripts/local_env.py'}",
        register=register, roborev_init=roborev_init, kata_init=kata_init,
        kata_mapping=kata_mapping, verify=accept_repo)


def init_repo(path, *, project=None, skip_kata=False, remove_guard=False):
    return repo_init_module().init_repo(path, init_repo_services(), project=project,
                                        skip_kata=skip_kata, remove_guard_only=remove_guard)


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


def accept(home=None, repos=()):
    """Read-only fresh-host acceptance: report each check, never print secret values."""
    home = Path.home() if home is None else Path(home)
    command = f"{sys.executable} {env_core.RUNTIME_ROOT / 'scripts/local_env.py'}"

    def links():
        for link, target in native_links(home):
            if not link.is_symlink() or link.resolve() != target.resolve():
                raise RuntimeError(f"{link} must link to {target}; rerun dist/install.sh")

    def extensions():
        packages = json.loads(env_core.private_read(env_core.STATE / "pi/settings.json")).get("packages", [])
        missing = [name for name in env_core.PI_EXTENSIONS if name not in packages]
        if missing:
            raise RuntimeError(f"missing {', '.join(missing)}; run {command} install-pi-extensions")
        if not env_core.PI_REVIEW_EXTENSION_PATH.is_file():
            raise RuntimeError(f"missing {env_core.PI_REVIEW_EXTENSION_PATH}")

    def binaries():
        missing = accept_binaries()
        if missing:
            raise RuntimeError(f"missing executables {', '.join(missing)}; rerun dist/install.sh")

    def submodules():
        drift = [line.split()[1] for line in accept_command_output("submodule").splitlines()
                 if line and line[0] != " "]
        if drift:
            raise RuntimeError(f"not at pinned gitlinks: {', '.join(drift)}; "
                               "run scripts/bootstrap-sources.sh after preserving local changes")

    def mcp():
        servers = json.loads(env_core.private_read(env_core.STATE / "pi/mcp.json"))["mcpServers"]
        output = accept_command_output("mcp")
        absent = [name for name in env_core.DEV_TOOL_MCP_SERVERS if name not in servers and dev_tools]
        if absent:
            raise RuntimeError(f"not configured: {', '.join(absent)}; rerun {command} setup")
        if not servers:
            return
        missing = [name for name in servers if f"{name}: connected" not in output]
        if missing:
            raise RuntimeError(f"not connected: {', '.join(missing)}; "
                               "inspect scripts/pi-local.py mcp list")

    def provider():
        try:
            model = json.loads(env_core.private_read(env_core.STATE / "usai.json"))["model"]
            entries = json.loads(env_core.private_read(env_core.STATE / "pi/models.json"))["providers"]["usai"]["models"]
        except (FileNotFoundError, KeyError, TypeError) as error:
            raise RuntimeError(f"run {command} configure-provider") from error
        if not any(isinstance(entry, dict) and entry.get("id") == model for entry in entries):
            raise RuntimeError(f"saved model is missing from pi/models.json; run {command} configure-provider")

    def key():
        try:
            usai.validate_key(env_core.private_read(usai.usai_key_path()))
        except UnicodeError:
            raise RuntimeError("USAi key file must contain a UTF-8 token; its value was not logged") from None
        except FileNotFoundError:
            raise RuntimeError(f"no private key; run {command} set-key") from None

    def github():
        if not github_signed_in():
            raise RuntimeError(f"no GitHub login; run {env_core.RUNTIME_ROOT / 'scripts/gh-local.py'} auth login "
                               "--hostname github.com --web --git-protocol https --insecure-storage")

    def pi():
        config = env_core.settings(create=False)
        env_core.verify_pi(config)
        if config.get("pi_version") != env_core.PI_VERSION:
            raise RuntimeError(f"saved pi_version differs from {env_core.PI_VERSION}; rerun setup")

    def service(name):
        return lambda: services.managed_service(name, required=True)

    def dev_tools_config():
        if env_core.dev_tools_installed(env_core.settings(create=False)):
            return
        markers = env_core.dev_tool_markers()
        if markers:
            raise RuntimeError(
                f"{', '.join(markers)} exist but environment.json records no Forge binary, so Pi "
                f"has no kata or kenn-forge tools; run {command} setup --forge-binary "
                f"{env_core.RUNTIME_ROOT / 'forge/kenn-forge'}")

    try:
        dev_tools = env_core.dev_tools_installed(env_core.settings(create=False))
    except (OSError, ValueError, RuntimeError):
        dev_tools = True
    checks = [("pi", pi), ("dev-tools-config", dev_tools_config), ("pi-extensions", extensions), ("binaries", binaries),
              ("submodules", submodules), *((("native-links", links),) if dev_tools else ()), ("mcp", mcp),
              *((f"service:{name}", service(name)) for name in (env_core.SERVICES if dev_tools
                                                                   else ("agentsview",))),
              ("usai-provider", provider), ("usai-key", key),
              *((("github-login", github),) if dev_tools else ()),
              *((f"repo:{Path(repo).expanduser().resolve()}", lambda repo=repo: accept_repo(Path(repo)))
                for repo in (repos if dev_tools else ()))]
    failures = []
    if not dev_tools:
        print("SKIP developer tools: Forge, Kata and roborev were not installed (optional)")
        try:
            github()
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


HANDOFF_BASES = {"forge": lambda: env_core.loopback(env_core.FORGE_PORT, "/api/v1"),
                 "roborev": lambda: env_core.loopback(env_core.ROBOREV_PORT, "/api"),
                 "agentsview": lambda: env_core.loopback(env_core.AGENTSVIEW_PORT, "/api/v1")}


def handoff_get(service, path, headers=None):
    """Read-only GET against one loopback service; isolated so tests can replace it."""
    request = urllib.request.Request(HANDOFF_BASES[service]() + path,
                                     headers={"Accept": "application/json", **(headers or {})})
    with env_core.HTTP.open(request, timeout=15) as response:
        return json.load(response)


def roborev_jobs(**query):
    """Yield the jobs the running roborev daemon lists for ``query``, following its pages lazily."""
    query = {**query, "limit": 200}
    while True:
        page = handoff_get("roborev", f"/jobs?{urllib.parse.urlencode(query)}")
        yield from page.get("jobs") or []
        if not page.get("has_more") or not page.get("next_cursor"):
            return
        query["cursor"] = page["next_cursor"]


def verify_handoff(workspace_id, commit=None):
    """Check one Forge Kata workspace's task, worktree, Pi, AgentsView and roborev linkage.

    Every probe is a read-only GET or git read; nothing is launched, claimed or closed.
    """
    failures, facts = [], {}

    def check(name, probe):
        try:
            detail = probe()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError,
                subprocess.SubprocessError) as error:
            failures.append(name)
            print(f"FAIL {name}: {error}", flush=True)
        else:
            print(f"PASS {name}: {detail}", flush=True)

    def git(*args):
        return subprocess.run(["git", "-C", str(facts["worktree"]), *args], text=True,
                              capture_output=True, check=True, timeout=15).stdout.strip()

    workspace = handoff_get("forge", f"/workspaces/{urllib.parse.quote(workspace_id)}")
    kata = workspace.get("kata") or {}
    facts["worktree"] = Path(workspace["worktree_path"]).resolve()

    def task_detail():
        path = f"/kata/daemons/{kata['daemon_id']}/issues/{kata['issue_uid']}"
        result = handoff_get("forge", path)
        issue = result["detail"]["issue"]
        if result.get("daemon_health") != "connected":
            raise RuntimeError(f"Kata daemon health is {result.get('daemon_health')}")
        if (issue["uid"], issue["title"]) != (kata["issue_uid"], kata["title"]):
            raise RuntimeError("Forge task detail differs from the workspace's Kata task")
        return f"{kata['qualified_id']} {issue['title']!r}"

    def task_mapping():
        expected = f"{workspace['repo_owner']}/{workspace['repo_name']}".lower()
        mappings = handoff_get("forge", "/kata/project-mappings",
                               {"X-Kenn-Forge-Kata-Daemon": kata["daemon_id"]})
        if mappings["daemon_id"] != kata["daemon_id"]:
            raise RuntimeError(f"Forge returned daemon {mappings['daemon_id']} mappings")
        mapping = next((project for project in mappings["projects"]
                       if project["project_uid"] == kata["project_uid"]), None)
        if mapping is None:
            raise RuntimeError(f"Forge has no mapping for Kata project {kata['project_uid']}")
        actual = (mapping.get("repo") or {}).get("repo_path", "").lower()
        if mapping["status"] != "mapped" or actual != expected:
            raise RuntimeError(f"project maps to {actual or mapping['status']}, not {expected}")
        return f"{kata['project_uid']} -> {expected}"

    def worktree():
        branch = git("branch", "--show-current")
        if branch != workspace["git_head_ref"]:
            raise RuntimeError(f"worktree is on {branch!r}, not {workspace['git_head_ref']!r}")
        return f"{facts['worktree']} on {branch}"

    def pi_launch():
        sessions = handoff_get("forge", f"/workspaces/{urllib.parse.quote(workspace_id)}/agent-sessions")
        session = next((item for item in sessions["sessions"] if item["agent"] == "pi"), None)
        if session is None:
            raise RuntimeError("Forge reports no Pi session for this workspace")
        facts["session"] = session["session_id"]
        return f"target {session['target_key']} session {session['session_id']}"

    def agentsview():
        if "session" not in facts:
            raise RuntimeError("no Pi session to look up")
        try:
            session = handoff_get("agentsview", f"/sessions/pi:{facts['session']}")
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"AgentsView has not indexed pi:{facts['session']} "
                               f"(HTTP {error.code})") from None
        if Path(session["cwd"]).resolve() != facts["worktree"]:
            raise RuntimeError(f"AgentsView session cwd is {session['cwd']}")
        return session["id"]

    def resume():
        if "session" not in facts:
            raise RuntimeError("no Pi session to resume")
        saved = next((env_core.STATE / "pi/sessions").rglob(f"*_{facts['session']}.jsonl"), None)
        if saved is None:
            raise RuntimeError("no saved Pi session file; Forge cannot resume with --session")
        return f"pi --session {facts['session']}"

    def review_job():
        sha = git("rev-parse", commit or "HEAD")
        job = next((job for job in roborev_jobs(branch=workspace["git_head_ref"], status="done",
                                                exclude_job_type="fix")
                    if env_core.roborev_job_head(job) == sha and job["status"] == "done"
                    and job.get("job_type") != "fix"
                    and Path(job["worktree_path"]).resolve() == facts["worktree"]), None)
        if job is None:
            raise RuntimeError(f"no finished roborev job in this worktree ends at {sha[:12]}")
        facts["job"] = job
        return f"job {job['id']} verdict {job.get('verdict')} {job.get('web_url', '')}".rstrip()

    def review_disposition():
        job = facts.get("job")
        if job is None:
            raise RuntimeError("no review job to dispose")
        if job.get("verdict") == "P":
            return "passed"
        if job.get("closed"):
            return "closed"
        responses = handoff_get("roborev", f"/comments?job_id={job['id']}")["responses"]
        if not responses:
            raise RuntimeError(f"failing job {job['id']} has no comment or close; "
                               f"record a disposition with roborev comment {job['id']}")
        return f"{len(responses)} stored response(s)"

    for name, probe in (("task-detail", task_detail), ("task-mapping", task_mapping),
                        ("worktree", worktree), ("pi-launch", pi_launch),
                        ("agentsview", agentsview), ("resume", resume),
                        ("review-job", review_job), ("review-disposition", review_disposition)):
        check(name, probe)
    # Forge renders its Reviews tab only for pull_request workspaces; a Kata workspace's
    # review linkage is the roborev post-commit route and standalone review page.
    if workspace["item_type"] == "pull_request":
        print("PASS native-review-ui: Forge Reviews tab", flush=True)
    else:
        print(f"GAP native-review-ui: Forge shows no Reviews tab for {workspace['item_type']} "
              "workspaces; use the roborev review page above", flush=True)
    print(f"Handoff: {8 - len(failures)}/8 checks passed; read-only, no model call.")
    return failures

"""Service clients and units: Forge, Kata, roborev and AgentsView, status, and the supervisor."""

import fcntl
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request

import env_core
import usai


def roborev_warnings(*, proc_root=Path("/proc")):
    """Read-only diagnostics: never start or signal another daemon."""
    warnings = []
    for host, family in ((env_core.LOOPBACK, socket.AF_INET), ("::1", socket.AF_INET6)):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex((host, 7373)) == 0:
                    warnings.append(f"unexpected listener at {host}:7373; managed roborev uses {env_core.ROBOREV_PORT}")
        except OSError:
            pass
    allowed = set()
    try:
        allowed.add(user_service_pid(env_core.ROBOREV_UNIT))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    try:
        saved = supervisor()
    except (OSError, ValueError, KeyError, RuntimeError):
        saved = None
    if saved:
        allowed.add(saved.get("children", {}).get("roborev"))
    for entry in proc_root.glob("[0-9]*"):
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
            if (Path(os.fsdecode(args[0])).name == "roborev"
                    and b"daemon" in args[1:] and b"run" in args[1:]
                    and int(entry.name) not in allowed):
                warnings.append(f"unmanaged roborev daemon PID {entry.name}; inspect before stopping it")
        except (OSError, ValueError):
            continue
    return warnings


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(env_core.loopback(env_core.FORGE_PORT, "/api/v1") + path, data=data,
                                     method=method, headers={"Content-Type": "application/json"})
    with env_core.HTTP.open(request, timeout=15) as response:
        return json.load(response) if response.status != 204 else None


def register_project(path):
    path = path.expanduser().resolve()
    if not path.is_dir():
        raise RuntimeError(f"project directory does not exist: {path}")
    subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                   capture_output=True, check=True, timeout=15)
    for project in api("GET", "/projects")["projects"]:
        if Path(project["local_path"]).resolve() == path:
            print(f"Project retained: {project['display_name']} ({project['id']})", flush=True)
            return project
    project = api("POST", "/projects", {"local_path": str(path), "display_name": path.name})
    print(f"Project registered: {project['display_name']} ({project['id']})", flush=True)
    return project


def process_identity(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return fields[19]


def supervisor():
    path = env_core.STATE / "runtime/supervisor.json"
    try:
        saved = json.loads(env_core.private_read(path))
    except FileNotFoundError:
        return None
    try:
        identity = process_identity(saved["pid"])
    except FileNotFoundError:
        print(f"WARNING: supervisor PID {saved['pid']} has exited; "
              "stale supervisor metadata retained.", file=sys.stderr)
        return None
    if identity != saved["start_time"]:
        raise RuntimeError("saved supervisor PID was reused; refusing to signal it")
    return saved


def check_ports(ports=None):
    for port in env_core.PORTS if ports is None else ports:
        bind_probe(port)


def bind_probe(port):
    """Bind ``port`` on loopback as the services do (TIME_WAIT is no conflict); raise ``OSError`` if taken."""
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((env_core.LOOPBACK, port))


def stop_process(process, timeout=15):
    """Terminate ``process``, kill it if it outlives ``timeout``; return True when SIGKILL was needed."""
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
        return True
    return False


def agentsview_request(method, path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    base = env_core.loopback(env_core.AGENTSVIEW_PORT, "/api")
    url = base + "/ping" if path == "/ping" else base + "/v1" + path
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with env_core.HTTP.open(request, timeout=timeout) as response:
        return json.load(response)


def agentsview_command():
    args = [str(env_core.RUNTIME_ROOT / "agentsview/agentsview"), "serve", "--host", env_core.LOOPBACK,
            "--port", str(env_core.AGENTSVIEW_PORT), "--no-browser", "--no-update-check"]
    if not (env_core.STATE / "agentsview-tracking.json").exists():
        args.append("--no-sync")
    return args


def direct_api_dirs():
    """Direct API session drop directories: the user's real home and the AgentsView service home."""
    real_home = pwd.getpwuid(os.getuid()).pw_dir
    return [f"{real_home}/.agentsview/direct-api", str(env_core.STATE / "home/.agentsview/direct-api")]


def configure_tracking(copilot_dir, pi_dirs, archive_content):
    env_core.settings()
    copilot_dir = copilot_dir.expanduser().resolve()
    if not (copilot_dir / "session-state").is_dir():
        raise RuntimeError("Copilot source must contain its existing session-state directory")
    env_core.private_dir(env_core.STATE / "pi/sessions")
    direct_api = direct_api_dirs()
    for directory in direct_api:
        # Writers may already have created these with default permissions, so do not require 0700.
        Path(directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    pi_dirs = list(dict.fromkeys(str(path.expanduser().resolve()) for path in pi_dirs))
    if not pi_dirs or any(not Path(path).is_dir() for path in pi_dirs):
        raise RuntimeError("each Pi source must be an existing sessions directory")
    saved = agentsview_request("GET", "/settings")
    excluded = sorted(provider["id"] for provider in saved["session_providers"]
                      if provider["id"] not in ("copilot", "pi", "direct-api"))
    path = env_core.STATE / "agentsview/config.toml"
    # Share the application's config lock so UI settings writes cannot be lost.
    with env_core.agentsview_config_lock(path, "configure-tracking"):
        text = env_core.private_read(path)
        config = tomllib.loads(text)
        prefix = ""
        for key, value in (("archive_content", archive_content), ("disabled_agents", excluded)):
            if key in config:
                if config[key] != value:
                    raise RuntimeError(f"existing AgentsView {key} differs; review the private config before changing it")
            else:
                prefix += f"{key} = {json.dumps(value)}\n"
        suffix = ""
        for agent, dirs in (("copilot", [str(copilot_dir)]), ("pi", pi_dirs),
                           ("direct-api", direct_api)):
            existing = config.get("agents", {}).get(agent)
            if existing is not None:
                if existing.get("dirs") != dirs:
                    raise RuntimeError(f"existing AgentsView {agent} directories differ; review before changing them")
            else:
                suffix += f"\n[agents.{agent}]\ndirs = {json.dumps(dirs)}\n"
        updated = prefix + text + ("\n" + suffix if suffix else "")
        tomllib.loads(updated)
        env_core.private_write(path, updated, replace=True)
        env_core.json_write(env_core.STATE / "agentsview-tracking.json", {
            "copilot_dir": str(copilot_dir), "pi_dirs": pi_dirs,
            "archive_content": archive_content,
        }, replace=True)
    print("Copilot/Pi tracking configured; source files and model routing are unchanged.")
    print(f"Archive policy: {archive_content}. Restart AgentsView to enable ingestion.")


USAI_PRICE_AS = {
    "claude_4_6_sonnet": "claude-sonnet-4-6",
    "claude_4_7_opus": "claude-opus-4-7",
    "claude_4_8_opus": "claude-opus-4-8",
    "gpt-5.6-sol-latest-guardrails-defaultv2": "gpt-5.6-sol",
    "gpt-6-luna-guardrails-high": "gpt-6-luna",
    "gpt-6-sol-latest-guardrails-defaultv2": "gpt-6-sol",
    "gpt-6.1-sol-latest-guardrails-defaultv2": "gpt-6.1-sol",
    "gpt_5_2_default_v2": "gpt-5.2",
    "gpt_5_4_default_v2": "gpt-5.4",
    "gpt_5_5_default_v2": "gpt-5.5",
}


def configure_agentsview_pricing():
    """Price guarded and underscore USAi deployments as their catalog models."""
    path = env_core.STATE / "agentsview/config.toml"
    with env_core.agentsview_config_lock(path, "configure-agentsview-pricing"):
        text = env_core.private_read(path)
        existing = tomllib.loads(text).get("custom_model_pricing", {})
        suffix = ""
        for model, target in USAI_PRICE_AS.items():
            if model in existing:
                if existing[model] != {"price_as": target}:
                    raise RuntimeError(f"existing custom_model_pricing for {model} differs; review before changing it")
            else:
                suffix += f'\n[custom_model_pricing."{model}"]\nprice_as = "{target}"\n'
        if suffix:
            updated = text + suffix
            tomllib.loads(updated)
            env_core.private_write(path, updated, replace=True)
    print("AgentsView prices USAi guarded and underscore deployments as their base models; restart AgentsView to apply.")


def agentsview_environment():
    env = env_core.base_environment()
    # Native Pi home overrides configured multi-directory discovery.
    env.pop("PI_CODING_AGENT_DIR")
    return env


def configure_private_pi_tracking():
    env_core.settings()
    copilot = env_core.STATE / "copilot"
    sessions = env_core.STATE / "pi/sessions"
    env_core.private_dir(sessions)
    path = env_core.STATE / "agentsview/config.toml"
    metadata = env_core.STATE / "agentsview-tracking.json"
    direct_api = direct_api_dirs()
    for directory in direct_api:
        # Writers may already have created these with default permissions, so do not require 0700.
        Path(directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    expected = {"archive_content": "usage", "agents": {
        "copilot": {"dirs": [str(copilot)]},
        "pi": {"dirs": [str(sessions)]}, "direct-api": {"dirs": direct_api}}}
    with env_core.agentsview_config_lock(path, "configure-private-pi-tracking"):
        config = tomllib.loads(env_core.private_read(path)) if path.exists() or path.is_symlink() else {}
        if metadata.exists() or metadata.is_symlink():
            tracking = json.loads(env_core.private_read(metadata))
            if config.get("archive_content") != tracking["archive_content"]:
                raise RuntimeError("existing AgentsView archive policy differs from tracking metadata")
            existing = config.get("agents", {}).get("direct-api") or {}
            if existing.get("dirs") != direct_api:
                raise RuntimeError("existing AgentsView direct-api directories differ; review before changing them")
            print("Existing configured AgentsView tracking preserved; no sources or archive policy changed.")
            return
        if config and config != expected:
            raise RuntimeError("existing AgentsView settings require explicit tracking configuration; not overwritten")
        env_core.private_write(path, 'archive_content = "usage"\n\n[agents.copilot]\n'
                      f'dirs = {json.dumps([str(copilot)])}\n\n[agents.pi]\n'
                      f'dirs = {json.dumps([str(sessions)])}\n\n[agents.direct-api]\n'
                      f'dirs = {json.dumps(direct_api)}\n')
        env_core.json_write(metadata, {"copilot_dir": str(copilot), "pi_dirs": [str(sessions)],
                              "archive_content": "usage"})
    print("AgentsView configured offline for private Copilot/Pi usage metadata only; no global sessions imported.")


def systemd_quote(value):
    value = str(value)
    if any(character in value for character in "\n\r\x00"):
        raise RuntimeError("systemd paths cannot contain line breaks or NUL")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def install_agentsview_service():
    env_core.settings()
    if not (env_core.STATE / "agentsview-tracking.json").exists():
        raise RuntimeError("configure-tracking before installing the AgentsView service")
    install_user_service(
        env_core.AGENTSVIEW_UNIT, "agentsview-run", "Engineer local agent session tracking",
        env_core.SERVICE_PORTS["agentsview"], lambda: managed_agentsview(required=True),
    )
    env_core.json_write(env_core.STATE / "agentsview-service.json", {"unit": env_core.AGENTSVIEW_UNIT}, replace=True)
    print(f"AgentsView user service enabled and responsive at {env_core.dashboard_url('agentsview')}")


def install_user_service(unit_name, command, description, ports, readiness, args=(),
                         executable=None, environment=(), working_directory=None,
                         require_stopped=False):
    active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit_name],
                            timeout=15)
    if active.returncode == 0:
        if require_stopped:
            raise RuntimeError(f"finish reviews and stop {unit_name} before selecting a different binary")
        readiness()
    elif active.returncode in (3, 4):
        check_ports(ports)
    else:
        raise RuntimeError(f"cannot inspect {unit_name}")
    subprocess.run(["systemctl", "--user", "show-environment"], check=True,
                   stdout=subprocess.DEVNULL, timeout=15)
    directory = env_core.STATE / "systemd"
    env_core.private_dir(directory)
    unit = directory / unit_name
    executable = " ".join(systemd_quote(value) for value in (executable or (
        sys.executable, env_core.RUNTIME_ROOT / "scripts/local_env.py", command, *args,
    )))
    environment_lines = "".join(f"Environment={systemd_quote(value)}\n" for value in environment)
    directory_line = ""
    if working_directory is not None:
        systemd_quote(working_directory)
        if not Path(working_directory).is_absolute():
            raise RuntimeError("systemd working directory must be absolute")
        directory_line = f"WorkingDirectory={str(working_directory).replace('%', '%%')}\n"
    text = (
        f"[Unit]\nDescription={description}\n"
        "[Service]\nType=simple\nUMask=0077\nNoNewPrivileges=true\n"
        f"{environment_lines}{directory_line}ExecStart={executable}\n"
        "Restart=on-failure\nRestartSec=5\nTimeoutStopSec=45\n"
        "[Install]\nWantedBy=default.target\n"
    )
    previous_unit = env_core.private_read(unit) if require_stopped and unit.exists() else None
    try:
        env_core.private_write(unit, text, replace=True)
        subprocess.run(["systemd-analyze", "--user", "verify", str(unit)], check=True, timeout=15)
        subprocess.run(["systemctl", "--user", "link", str(unit)], check=True, timeout=15)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=15)
        subprocess.run(["systemctl", "--user", "enable", "--now", unit_name],
                       check=True, timeout=60)
        deadline = time.monotonic() + 60
        while True:
            try:
                readiness()
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError, FileNotFoundError):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"{unit_name} readiness timed out; inspect its user journal")
                time.sleep(0.5)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        if require_stopped:
            if previous_unit is None:
                unit.unlink(missing_ok=True)
            else:
                env_core.private_write(unit, previous_unit, replace=True)
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=15)
        raise


def user_service_pid(unit_name):
    result = subprocess.run(
        ["systemctl", "--user", "show", unit_name,
         "--property=ActiveState,MainPID"], check=True, text=True, capture_output=True, timeout=15,
    )
    properties = dict(line.split("=", 1) for line in result.stdout.splitlines())
    if properties["ActiveState"] != "active" or int(properties["MainPID"]) <= 0:
        raise RuntimeError(f"{unit_name} is not active; start it with systemctl --user")
    return int(properties["MainPID"])


def managed_agentsview(*, required=False):
    if not required and not (env_core.STATE / "agentsview-service.json").exists():
        return None
    pid = user_service_pid(env_core.AGENTSVIEW_UNIT)
    health = agentsview_request("GET", "/ping", timeout=3)
    if health.get("pid") != pid or health.get("healthy") is not True or not health.get("version"):
        raise RuntimeError("AgentsView health does not match the managed user service")
    return {"unit": env_core.AGENTSVIEW_UNIT, "pid": pid, "version": health["version"]}


def agentsview_run():
    env_core.settings()
    tracking = json.loads(env_core.private_read(env_core.STATE / "agentsview-tracking.json"))
    config = tomllib.loads(env_core.private_read(env_core.STATE / "agentsview/config.toml"))
    if config.get("archive_content") != tracking["archive_content"]:
        raise RuntimeError("AgentsView archive policy differs from the configured tracking policy")
    check_ports(env_core.SERVICE_PORTS["agentsview"])
    command = agentsview_command()
    os.chdir(env_core.STATE / "home")
    os.execve(command[0], command, agentsview_environment())


def validate_roborev_config():
    config = tomllib.loads(env_core.private_read(env_core.STATE / "roborev/config.toml"))
    if (config.get("server_addr") != env_core.loopback_address(env_core.ROBOREV_PORT)
            or config.get("web", {}).get("listen") != env_core.loopback_address(env_core.ROBOREV_WEB_PORT)):
        raise RuntimeError("roborev must retain the documented loopback API and UI ports")
    usai_path = env_core.STATE / "usai.json"
    if usai_path.exists():
        usai_cfg = json.loads(env_core.private_read(usai_path))
        coder_model = usai_cfg.get("model")
        review_model = usai_cfg.get("review_model")
        configured_review = config.get("review_model") or config.get("default_model")
        if review_model is not None:
            usai.validate_paired_models(coder_model, review_model)
            if (config.get("review_model") != review_model
                    or config.get("default_model") != review_model):
                raise RuntimeError(
                    "roborev review_model/default_model does not match the configured USAi review_model"
                )
        elif configured_review is not None:
            raise RuntimeError(
                "roborev defines review_model/default_model without a paired USAi review_model in usai.json"
            )


def node_environment(node_executable, *, roborev_executable=None):
    node = node_executable.expanduser().resolve()
    env_core.require_executable(node, f"missing executable Node runtime for Pi agents: {node}")
    env = env_core.base_environment(roborev_executable)
    env["PATH"] = str(node.parent) + os.pathsep + env["PATH"]
    return env


def roborev_command(binary=None):
    binary = env_core.roborev_binary() if binary is None else binary
    env_core.require_executable(binary, f"missing executable roborev binary: {binary}")
    return [str(binary), "daemon", "run",
            "--addr", env_core.loopback_address(env_core.ROBOREV_PORT), "--config", str(env_core.STATE / "roborev/config.toml")]


def install_roborev_service(binary=None):
    config = env_core.settings()
    validate_roborev_config()
    node = env_core.resolve_node("Node must be on this shell's PATH before installing roborev")
    previous_binary = env_core.roborev_binary()
    binary = previous_binary if binary is None else binary.expanduser().resolve()
    command = roborev_command(binary)
    env = node_environment(node, roborev_executable=binary)
    env_core.verify_pi(config, env=env)
    install_user_service(
        env_core.ROBOREV_UNIT, None, "Engineer local code review",
        env_core.SERVICE_PORTS["roborev"], lambda: managed_roborev(required=True, binary=binary),
        executable=command, environment=tuple(f"{key}={value}" for key, value in env.items()),
        working_directory=env_core.STATE / "home",
        require_stopped=binary != previous_binary,
    )
    env_core.json_write(env_core.STATE / "roborev-service.json", {"unit": env_core.ROBOREV_UNIT, "binary": str(binary)}, replace=True)
    print(f"roborev user service enabled and responsive at {env_core.dashboard_url('roborev')}")


def managed_roborev(*, required=False, binary=None):
    if not required and not (env_core.STATE / "roborev-service.json").exists():
        return None
    pid = user_service_pid(env_core.ROBOREV_UNIT)
    # Ping first: until the unit's wrapper execs roborev, MainPID is still Python.
    health = env_core.get_json(env_core.loopback(env_core.ROBOREV_PORT, "/api/ping"))
    if health.get("pid") != pid or health.get("ok") is not True or not health.get("version"):
        raise RuntimeError("roborev health does not match the managed user service")
    if binary is not None and not os.path.samefile(f"/proc/{pid}/exe", binary):
        raise RuntimeError("running roborev executable differs from the requested binary; "
                           "finish reviews, stop the service and reinstall before restarting")
    status = env_core.get_json(env_core.loopback(env_core.ROBOREV_PORT, "/api/status"))
    if status.get("version") != health["version"]:
        raise RuntimeError("roborev database status does not match its health version")
    env_core.require_html(env_core.loopback(env_core.ROBOREV_WEB_PORT, "/reviews"), "roborev review dashboard is not healthy")
    return {"unit": env_core.ROBOREV_UNIT, "pid": pid, "version": health["version"]}


def roborev_run(node_executable):
    config = env_core.settings()
    validate_roborev_config()
    env = node_environment(node_executable)
    env_core.verify_pi(config, env=env)
    check_ports(env_core.SERVICE_PORTS["roborev"])
    command = roborev_command()
    os.chdir(env_core.STATE / "home")
    os.execve(command[0], command, env)


def validate_forge_config():
    config = tomllib.loads(env_core.private_read(env_core.STATE / "forge/config.toml"))
    if config.get("host") != env_core.LOOPBACK or config.get("port") != env_core.FORGE_PORT:
        raise RuntimeError("Forge must retain the documented loopback port")
    return config


def forge_command(config):
    binary = Path(config["forge_binary"])
    env_core.require_executable(binary, f"missing executable Forge binary: {binary}")
    forge_config = validate_forge_config()
    command = [str(binary), "serve", "--config", str(env_core.STATE / "forge/config.toml"),
               "--host", env_core.LOOPBACK, "--port", str(env_core.FORGE_PORT)]
    if not forge_config.get("repos"):
        command.append("--disable-sync")
    return command


def forge_probe():
    """Report an unmanaged Forge; managed service health is checked separately."""
    try:
        health = env_core.get_json(env_core.loopback(env_core.FORGE_PORT, "/healthz"))
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
        return None
    if health.get("status") != "ok" or not health.get("version"):
        raise RuntimeError("something is answering the Forge port without healthy Forge identity")
    return {"managed": False, "version": health["version"],
            "revision": health.get("revision")}


def install_forge_service():
    config = env_core.settings()
    validate_forge_config()
    node = env_core.resolve_node("Node must be on this shell's PATH before installing Forge")
    env_core.verify_pi(config, env=node_environment(node))
    forge_command(config)
    env_core.private_dir(env_core.STATE / "gh")
    install_user_service(
        env_core.FORGE_UNIT, "forge-run", "Engineer local workspaces and coding agents",
        env_core.SERVICE_PORTS["forge"], lambda: managed_forge(required=True),
        args=("--node-executable", node),
    )
    env_core.json_write(env_core.STATE / "forge-service.json", {"unit": env_core.FORGE_UNIT}, replace=True)
    print(f"Forge user service enabled and responsive at {env_core.dashboard_url('forge')}")


def managed_forge(*, required=False):
    if not required and not (env_core.STATE / "forge-service.json").exists():
        return None
    pid = user_service_pid(env_core.FORGE_UNIT)
    env_core.private_dir(env_core.STATE / "forge", create=False)
    path = env_core.STATE / "forge" / f"daemon.{pid}.json"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        # Native runtime metadata can be 0644 inside the private data directory.
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022):
            raise RuntimeError(f"expected owned, non-writable-by-others Forge runtime metadata: {path}")
        runtime = json.load(stream)
    if (runtime.get("pid") != pid or runtime.get("service") != "kenn-forge"
            or runtime.get("address") != env_core.loopback_address(env_core.FORGE_PORT)
            or runtime.get("metadata", {}).get("data_dir") != str(env_core.STATE / "forge")
            or runtime.get("metadata", {}).get("config_path") != str(env_core.STATE / "forge/config.toml")):
        raise RuntimeError("Forge runtime identity does not match the managed user service")
    health = env_core.get_json(env_core.loopback(env_core.FORGE_PORT, "/healthz"))
    if (health.get("status") != "ok" or not health.get("version")
            or health["version"] != runtime.get("version") or not health.get("revision")):
        raise RuntimeError("Forge database health does not match its runtime identity")
    env_core.require_html(env_core.loopback(env_core.FORGE_PORT, "/"), "Forge dashboard is not healthy")
    return {"unit": env_core.FORGE_UNIT, "pid": pid, "version": health["version"],
            "revision": health["revision"]}


def forge_run(node_executable=None):
    config = env_core.settings()
    validate_forge_config()
    node_executable = env_core.resolve_node("Node must be on this shell's PATH or passed with --node-executable",
                                   node_executable)
    env = node_environment(node_executable)
    env_core.verify_pi(config, env=env)
    check_ports(env_core.SERVICE_PORTS["forge"])
    command = forge_command(config)
    env_core.private_dir(env_core.STATE / "gh")
    os.chdir(env_core.STATE / "home")
    os.execve(command[0], command, env)


def validate_kata_config():
    config = tomllib.loads(env_core.private_read(env_core.STATE / "kata/config.toml"))
    if config.get("listen") != env_core.loopback_address(env_core.KATA_PORT) or config.get("web", {}).get("listen"):
        raise RuntimeError("Kata must retain the documented loopback API and shared UI port")


def kata_command():
    binary = env_core.RUNTIME_ROOT / "kata/kata"
    env_core.require_executable(binary, "missing executable Kata binary; build it before starting the service")
    return [str(binary), "daemon", "start", "--foreground", "--no-auto-token",
            "--listen", env_core.loopback_address(env_core.KATA_PORT)]


def kata_environment():
    return {
        "HOME": str(Path.home()),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "KATA_HOME": str(env_core.STATE / "kata"),
        "KATA_DSN": str(env_core.STATE / "kata/kata.db"),
        "KATA_DB": "",
        "KATA_TELEMETRY_ENABLED": "0",
        **env_core.network_environment(),
    }


def kata_service_command():
    env = Path("/usr/bin/env")
    env_core.require_executable(env, "missing /usr/bin/env required to isolate the Kata service environment")
    environment = [f"{key}={value}" for key, value in kata_environment().items()]
    return [str(env), "-i", *environment, *kata_command()]


def install_kata_service():
    env_core.settings()
    validate_kata_config()
    install_user_service(
        env_core.KATA_UNIT, None, "Engineer local task ledger",
        env_core.SERVICE_PORTS["kata"], lambda: managed_kata(required=True),
        executable=kata_service_command(),
    )
    env_core.json_write(env_core.STATE / "kata-service.json", {"unit": env_core.KATA_UNIT}, replace=True)
    print(f"Kata user service enabled and responsive at {env_core.dashboard_url('kata')}")


def managed_kata(*, required=False):
    if not required and not (env_core.STATE / "kata-service.json").exists():
        return None
    pid = user_service_pid(env_core.KATA_UNIT)
    ping = env_core.get_json(f"{env_core.KATA_URL}/api/v1/ping")
    if (ping.get("pid") != pid or ping.get("service") != "kata"
            or ping.get("ok") is not True or not ping.get("version")):
        raise RuntimeError("Kata health does not match the managed user service")
    health = env_core.get_json(f"{env_core.KATA_URL}/api/v1/health")
    if (health.get("ok") is not True or health.get("version") != ping["version"]
            or health.get("db_path") != str(env_core.STATE / "kata/kata.db")
            or type(health.get("schema_version")) is not int or health["schema_version"] <= 0
            or not health.get("api_schema_version")):
        raise RuntimeError("Kata database health does not match its private profile")
    env_core.require_html(f"{env_core.KATA_URL}/kata", "Kata task dashboard is not healthy")
    return {"unit": env_core.KATA_UNIT, "pid": pid, "version": ping["version"],
            "schema_version": health["schema_version"],
            "api_schema_version": health["api_schema_version"]}


MANAGED_SERVICES = {"kata": lambda **kw: managed_kata(**kw), "agentsview": lambda **kw: managed_agentsview(**kw),
                    "roborev": lambda **kw: managed_roborev(**kw), "forge": lambda **kw: managed_forge(**kw)}


def managed_service(name, **kwargs):
    """Check one installed service with its ``managed_<name>`` function (looked up on each call)."""
    return MANAGED_SERVICES[name](**kwargs)


def managed_services():
    services = {name: managed_service(name) for name in env_core.SERVICES
                if name in env_core.installed_services()}
    return {name: service for name, service in services.items() if service is not None}


def supervised_ports(external_services):
    external_ports = {port for name in external_services for port in env_core.SERVICE_PORTS[name]}
    installed = {port for name in env_core.installed_services() for port in env_core.SERVICE_PORTS[name]}
    return tuple(port for port in env_core.PORTS if port in installed and port not in external_ports)


def model_routing():
    usai_path = env_core.STATE / "usai.json"
    if not usai_path.exists():
        return None
    usai_cfg = json.loads(env_core.private_read(usai_path))
    coder_model = usai_cfg.get("model")
    review_model = usai_cfg.get("review_model") or coder_model
    coder_family = usai.usai_model_family(coder_model) if coder_model else None
    reviewer_family = usai.usai_model_family(review_model) if review_model else None
    return {
        "coder_model": coder_model,
        "coder_family": coder_family,
        "reviewer_model": review_model,
        "reviewer_family": reviewer_family,
        "paired_adversarial": bool(
            coder_family in usai.ADVERSARIAL_MODEL_FAMILIES
            and reviewer_family in usai.ADVERSARIAL_MODEL_FAMILIES
            and coder_family != reviewer_family
        ),
    }


def status():
    env_core.settings()
    external = managed_services()
    saved = supervisor()
    if saved and external:
        saved.setdefault("external_services", {}).update(external)
    forge = ({"managed": True, **external["forge"]} if "forge" in external
             else forge_probe() if env_core.dev_tools_installed() else None)
    return {"stack": "running" if saved else "stopped", "supervisor": saved,
            "agentsview_service": external.get("agentsview"),
            "roborev_service": external.get("roborev"),
            "roborev_warnings": roborev_warnings(),
            "forge_service": external.get("forge"),
            "port_offset": env_core.PORT_OFFSET,
            "forge": forge,
            "kata_service": external.get("kata"),
            "model_routing": model_routing(),
            "projects": api("GET", "/projects") if forge else None}


def _planned_supervised_services(config, external):
    agentsview = (
        "agentsview", env_core.RUNTIME_ROOT / "agentsview/agentsview", agentsview_command()[1:],
        env_core.loopback(env_core.AGENTSVIEW_PORT, "/api/ping"),
    )
    services = [agentsview]
    if env_core.dev_tools_installed(config):
        validate_roborev_config()
        validate_kata_config()
        forge = forge_command(config)
        roborev = roborev_command()
        services = [
            ("roborev", Path(roborev[0]), roborev[1:], env_core.loopback(env_core.ROBOREV_PORT, "/api/status")),
            ("kata", env_core.RUNTIME_ROOT / "kata/kata", kata_command()[1:], f"{env_core.KATA_URL}/api/v1/health"),
            agentsview,
            ("forge", Path(forge[0]), forge[1:], env_core.loopback(env_core.FORGE_PORT, "/healthz")),
        ]
    return [service for service in services if service[0] not in external]


def _assert_service_healthy(name, process, health):
    with env_core.HTTP.open(health, timeout=2) as response:
        payload = json.load(response)
    if not payload.get("version"):
        raise RuntimeError(f"{name} health response has no version")
    if name in ("kata", "agentsview") and payload.get("ok") is not True:
        raise RuntimeError(f"{name} did not report a healthy API")
    if name == "forge" and payload.get("status") != "ok":
        raise RuntimeError("Forge did not report a healthy API")
    if name == "agentsview" and (payload.get("pid") != process.pid or payload.get("healthy") is not True):
        raise RuntimeError("AgentsView answered from another process or is unhealthy")


def _spawn_supervised_service(name, binary, args):
    if not binary.is_file():
        raise RuntimeError(f"missing {name} binary: {binary}")
    log_path = env_core.STATE / "logs" / f"{name}.log"
    env_core.private_write(log_path, "")
    env = agentsview_environment() if name == "agentsview" else env_core.base_environment()
    if name == "kata":
        env.update(kata_environment())
    with open(log_path, "a") as log:
        process = subprocess.Popen(
            [str(binary), *args],
            cwd=env_core.STATE / "home",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    return process, log_path


def _await_service_ready(name, process, health, log_path, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        if process.poll() is not None:
            raise RuntimeError(f"{name} exited {process.returncode}; inspect {log_path}")
        try:
            _assert_service_healthy(name, process, health)
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{name} readiness timed out; inspect {log_path}")
            time.sleep(0.2)


def _shutdown_supervised_services(children, saved_supervisor, owned_ports, lock_fd):
    failures = []
    for name, process in reversed(children):
        if stop_process(process):
            failures.append(f"{name} required SIGKILL")
        print(f"{name} stopped", flush=True)
    if children or saved_supervisor:
        try:
            check_ports(owned_ports)
        except OSError:
            failures.append("a documented listener port is still occupied")
        env_core.json_write(env_core.STATE / "runtime/shutdown.json", {"ok": not failures, "errors": failures}, replace=True)
        (env_core.STATE / "runtime/supervisor.json").unlink(missing_ok=True)
    os.close(lock_fd)
    if failures:
        raise RuntimeError("; ".join(failures))


def serve():
    config = env_core.settings()
    env_core.verify_pi(config)
    lock_fd = os.open(env_core.STATE / "runtime/owner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    children = []
    saved_supervisor = False
    owned_ports = ()
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("the local environment already has an owner; use status or stop") from error
        external = managed_services()
        owned_ports = supervised_ports(external)
        check_ports(owned_ports)
        services = _planned_supervised_services(config, external)
        for name, service in external.items():
            print(f"{name} retained under {service['unit']} (PID {service['pid']})", flush=True)

        def interrupted(signum, _frame):
            raise SystemExit(128 + signum)

        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, interrupted)
        for name, binary, args, health in services:
            process, log_path = _spawn_supervised_service(name, binary, args)
            children.append((name, process))
            _await_service_ready(name, process, health, log_path)
            print(f"{name} ready (PID {process.pid})", flush=True)
        saved = {"pid": os.getpid(), "start_time": process_identity(os.getpid()),
                 "children": {name: process.pid for name, process in children},
                 "external_services": external}
        env_core.json_write(env_core.STATE / "runtime/supervisor.json", saved, replace=True)
        saved_supervisor = True
        print("Local environment ready; " + (f"Forge: {env_core.loopback(env_core.FORGE_PORT, '/')}" if env_core.dev_tools_installed(config)
              else f"AgentsView: {env_core.loopback(env_core.AGENTSVIEW_PORT, '/')}"), flush=True)
        print("Ctrl+C or `python3 scripts/local_env.py stop` stops owned services, not saved data.", flush=True)
        while True:
            for name, process in children:
                if process.poll() is not None:
                    raise RuntimeError(f"{name} exited {process.returncode}; stopping owned services")
            time.sleep(0.5)
    finally:
        _shutdown_supervised_services(children, saved_supervisor, owned_ports, lock_fd)


def stop():
    env_core.settings()
    saved = supervisor()
    if saved is None:
        print("No live supervisor; no process was signaled. "
              "Independently managed services were left untouched.")
        return
    os.kill(saved["pid"], signal.SIGTERM)
    deadline = time.monotonic() + 70
    while (env_core.STATE / "runtime/supervisor.json").exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("supervisor shutdown timed out; inspect local logs; no other PID was signaled")
        time.sleep(0.2)
    result = json.loads(env_core.private_read(env_core.STATE / "runtime/shutdown.json"))
    if not result["ok"]:
        raise RuntimeError("shutdown was incomplete: " + "; ".join(result["errors"]))
    saved_external = saved.get("external_services", {})
    check_ports(supervised_ports(saved_external))
    print("Owned services stopped; settings, projects, sessions and databases are retained.")
    for name, service in saved_external.items():
        print(f"{name} is managed separately by {service['unit']}; this command did not stop it.")

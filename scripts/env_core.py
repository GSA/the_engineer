"""Shared base of the local environment: paths, ports, pins, private file I/O and process environments."""

import contextlib
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import urllib.request


ROOT = Path(__file__).resolve().parent.parent

import private_io  # noqa: E402


def env_setting(environment, suffix):
    """Read ENGINEER_<suffix>; return (name, value)."""
    name = "ENGINEER_" + suffix
    return name, environment.get(name, "").strip()


def resolve_runtime_root(source_root, environment=None):
    environment = os.environ if environment is None else environment
    name, override = env_setting(environment, "RUNTIME_ROOT")
    if override:
        runtime_root = Path(override).expanduser()
        if not runtime_root.is_absolute():
            raise RuntimeError(f"{name} must be an absolute path")
        runtime_root = runtime_root.resolve()
        if not runtime_root.is_dir():
            raise RuntimeError(f"{name} must name an existing directory")
        return runtime_root
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=source_root, text=True, capture_output=True, check=False, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return source_root
    if result.returncode != 0 or not result.stdout.strip():
        return source_root
    common = Path(result.stdout.strip())
    if not common.is_absolute():
        common = source_root / common
    common = common.resolve()
    return source_root if common == (source_root / ".git").resolve() else common.parent


RUNTIME_ROOT = resolve_runtime_root(ROOT)

# The one canonical coder contract; setup installs it as the private Pi AGENTS.md.
CODER_CONTRACT = ROOT / "scripts/pi-coder-contract.md"

STATE = RUNTIME_ROOT / ".local/environment"

GLOBAL_PI = Path.home() / ".pi/agent"

PI_VERSION = "1.11.0"

LEGACY_PI_REVIEW_EXTENSION = "npm:@nqbao/pi-json-schema@0.1.1"

PI_REVIEW_EXTENSION_PATH = RUNTIME_ROOT / "scripts/pi-extensions/json-schema.ts"

PI_REVIEW_EXTENSION = str(PI_REVIEW_EXTENSION_PATH)

PI_SUBAGENTS_EXTENSION = "npm:pi-subagents@0.91.0"

PI_EXTENSIONS = (PI_SUBAGENTS_EXTENSION,)

PROTECTED_BRANCHES = ("main", "master")

ROBOREV_REVIEW_JOB_TYPES = ("review", "range")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects when probing loopback services or authenticated gateways."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def roborev_job_head(job):
    """Return the ending commit ref for a single-commit or range roborev job."""
    return str(job.get("git_ref", "")).split("..")[-1]


def toolchain_pins(path=None):
    """Parse scripts/toolchain.env (KEY=value lines), the one home of every toolchain pin."""
    path = Path(__file__).resolve().with_name("toolchain.env") if path is None else Path(path)
    lines = (line.strip() for line in path.read_text().splitlines())
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


TOOLCHAIN_PINS = toolchain_pins()

GH_VERSION = TOOLCHAIN_PINS["GH_VERSION"]

GH_BINARY = RUNTIME_ROOT / f".local/tools/gh-{GH_VERSION}/bin/gh"

JQ_VERSION = TOOLCHAIN_PINS["JQ_VERSION"]

JQ_BINARY = RUNTIME_ROOT / f".local/tools/jq-{JQ_VERSION}/bin/jq"

RTK_VERSION = TOOLCHAIN_PINS["RTK_VERSION"]

RTK_BINARY = RUNTIME_ROOT / f".local/tools/rtk-{RTK_VERSION}/bin/rtk"

RUFF_VERSION = TOOLCHAIN_PINS["RUFF_VERSION"]

RUFF_BINARY = RUNTIME_ROOT / f".local/tools/ruff-{RUFF_VERSION}/bin/ruff"

BUN_VERSION = TOOLCHAIN_PINS["BUN_VERSION"]

BUN_BINARY = RUNTIME_ROOT / f".local/tools/bun-{BUN_VERSION}/node_modules/@oven/bun-linux-x64/bin/bun"

PYDEPS_DIR = RUNTIME_ROOT / ".local/tools/pydeps"

DEFAULT_PORTS = {"roborev": 17373, "roborev_web": 17374, "kata": 17777,
                 "agentsview": 18080, "forge": 18091, "forge_mcp": 18092}

UNIT_PREFIX = "engineer"

# Service start order (stop runs in reverse so Forge never outlives Kata/roborev). Every other
# list of services, units, ports or pages derives from this one table.
SERVICES = ("kata", "agentsview", "roborev", "forge")

# Without the developer tools (Forge, Kata, roborev) only the AgentsView usage dashboard runs.
BASIC_SERVICES = ("agentsview",)

# Every web page Engineer can run, in display order: (service key, name).
DASHBOARDS = (("forge", "Forge"), ("kata", "Kata"), ("roborev", "roborev"), ("agentsview", "AgentsView"))


def unit_name(service):
    return f"{UNIT_PREFIX}-{service}.service"


UNITS = {name: unit_name(name) for name in SERVICES}

AGENTSVIEW_UNIT, ROBOREV_UNIT, FORGE_UNIT, KATA_UNIT = (UNITS[name] for name in
                                                        ("agentsview", "roborev", "forge", "kata"))

TMUX_LABEL = f"{UNIT_PREFIX}-local"

HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))

LOOPBACK = "127.0.0.1"


def loopback(port, path=""):
    """The http URL of ``path`` on a loopback ``port``."""
    return f"http://{LOOPBACK}:{port}{path}"


def loopback_address(port):
    return f"{LOOPBACK}:{port}"


def is_executable_file(path):
    return path.is_file() and os.access(path, os.X_OK)


def require_executable(path, message):
    """Return ``path`` when it is an executable regular file; else raise ``RuntimeError(message)``."""
    if not is_executable_file(path):
        raise RuntimeError(message)
    return path


def get_json(url, timeout=3):
    with HTTP.open(url, timeout=timeout) as response:
        return json.load(response)


def require_html(url, message, timeout=3):
    """Raise ``RuntimeError(message)`` unless ``url`` answers 200 with an HTML page."""
    request = urllib.request.Request(url, headers={"Accept": "text/html"})
    with HTTP.open(request, timeout=timeout) as response:
        if response.status != 200 or "text/html" not in response.headers.get("Content-Type", ""):
            raise RuntimeError(message)


def resolve_node(missing, explicit=None):
    """The explicit Node path, else the one on PATH; ``RuntimeError(missing)`` when neither exists."""
    node = explicit or shutil.which("node")
    if node is None:
        raise RuntimeError(missing)
    return Path(node).expanduser().resolve()


def check_unit_prefix(config_path=None):
    """Refuse a saved environment that does not record the engineer-* service units."""
    config_path = STATE / "environment.json" if config_path is None else Path(config_path)
    try:
        saved = json.loads(config_path.read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        raise RuntimeError(f"cannot read {config_path}: {error}") from error
    prefix = saved.get("unit_prefix") if isinstance(saved, dict) else None
    if prefix != UNIT_PREFIX:
        raise RuntimeError(
            f"{config_path} records unit_prefix {prefix!r}; Engineer manages only "
            f"{UNIT_PREFIX}-* services. Migrate this install's services to {UNIT_PREFIX}-* "
            f"and set unit_prefix to {UNIT_PREFIX!r}, or reinstall.")


def parse_port_offset(value, source="ENGINEER_PORT_OFFSET"):
    if isinstance(value, str):
        if not re.fullmatch(r"\d{1,5}", value.strip()):
            raise RuntimeError(f"{source} must be a non-negative integer")
        value = int(value.strip())
    if type(value) is not int or value < 0:
        raise RuntimeError(f"{source} must be a non-negative integer")
    shifted = {port + value for port in DEFAULT_PORTS.values()}
    if max(shifted) > 65535:
        raise RuntimeError(f"{source} moves a service port above 65535")
    # Distros on one WSL2 VM share 127.0.0.1, so a shifted stack must avoid every default port.
    if value and shifted & set(DEFAULT_PORTS.values()):
        raise RuntimeError(f"{source}={value} overlaps the default ports; use e.g. 1000")
    return value


def resolve_port_offset(environment=None, config_path=None):
    """Use ENGINEER_PORT_OFFSET, else the saved offset, else 0."""
    environment = os.environ if environment is None else environment
    name, value = env_setting(environment, "PORT_OFFSET")
    if value:
        return parse_port_offset(value, name)
    config_path = STATE / "environment.json" if config_path is None else config_path
    try:
        saved = json.loads(Path(config_path).read_text())
    except (OSError, ValueError):
        return 0
    return parse_port_offset(saved.get("port_offset", 0), "saved port_offset")


def configure_ports(offset):
    global PORT_OFFSET, ROBOREV_PORT, ROBOREV_WEB_PORT, KATA_PORT, AGENTSVIEW_PORT
    global FORGE_PORT, FORGE_MCP_PORT, KATA_URL, PORTS, SERVICE_PORTS
    PORT_OFFSET = parse_port_offset(offset)
    ROBOREV_PORT = DEFAULT_PORTS["roborev"] + PORT_OFFSET
    ROBOREV_WEB_PORT = DEFAULT_PORTS["roborev_web"] + PORT_OFFSET
    KATA_PORT = DEFAULT_PORTS["kata"] + PORT_OFFSET
    AGENTSVIEW_PORT = DEFAULT_PORTS["agentsview"] + PORT_OFFSET
    FORGE_PORT = DEFAULT_PORTS["forge"] + PORT_OFFSET
    FORGE_MCP_PORT = DEFAULT_PORTS["forge_mcp"] + PORT_OFFSET
    KATA_URL = loopback(KATA_PORT)
    PORTS = (ROBOREV_PORT, ROBOREV_WEB_PORT, KATA_PORT, AGENTSVIEW_PORT, FORGE_PORT)
    SERVICE_PORTS = {"agentsview": (AGENTSVIEW_PORT,), "roborev": (ROBOREV_PORT, ROBOREV_WEB_PORT),
                     "kata": (KATA_PORT,), "forge": (FORGE_PORT,)}


configure_ports(resolve_port_offset())

check_unit_prefix()


def dashboard_url(key):
    return {"forge": loopback(FORGE_PORT, "/"), "kata": f"{KATA_URL}/kata",
            "roborev": loopback(ROBOREV_WEB_PORT, "/reviews"),
            "agentsview": loopback(AGENTSVIEW_PORT, "/")}[key]


def dashboard_links(services=SERVICES):
    """The web pages of ``services`` as (key, name, url), in display order."""
    return [(key, name, dashboard_url(key)) for key, name in DASHBOARDS if key in services]


def private_dir(path, *, create=True):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError(f"expected an owned private directory (0700): {path}")


def private_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError(f"expected an owned private regular file (0600): {path}")
        return stream.read()


def private_write(path, text, *, replace=False):
    if path.exists() or path.is_symlink():
        private_read(path)
        if not replace:
            return
    private_io.atomic_write(path, text, replace=replace)


@contextlib.contextmanager
def agentsview_config_lock(config_path, command):
    """Hold the application's config lock (`<config>.lock`) so UI settings writes cannot be lost."""
    lock_fd = os.open(str(config_path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"AgentsView config is busy; retry {command}") from error
        yield


def dev_tools_installed(config=None):
    """True when setup recorded Forge, so the developer tools (Forge, Kata, roborev) are installed."""
    if config is None:
        try:
            config = json.loads(private_read(STATE / "environment.json"))
        except FileNotFoundError:
            return False
    return "forge_binary" in config


DEV_TOOLS_REMOVED_MARKER = "dev-tools-removed.json"


def dev_tool_markers():
    """Service markers that show a developer-tools install lost its Forge binary by accident.

    Empty after an explicit ``setup --without-dev-tools``, which records that choice.
    """
    if (STATE / DEV_TOOLS_REMOVED_MARKER).exists():
        return []
    return [name for name in ("forge-service.json", "kata-service.json", "roborev-service.json")
            if (STATE / name).exists()]


def installed_services(config=None):
    return SERVICES if dev_tools_installed(config) else BASIC_SERVICES


def install_forge_extension():
    """Install the Forge workspace extension directory; Pi loads extensions/forge-workspace/index.ts.

    Without the developer tools the extension is removed: it reports to Forge and guards roborev.
    """
    source = RUNTIME_ROOT / "scripts/pi-extensions/forge-workspace"
    destination = STATE / "pi/extensions/forge-workspace"
    if not dev_tools_installed():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        return
    if not source.is_dir():
        return
    private_dir(STATE / "pi/extensions")
    private_dir(destination)
    names = {path.name: path for path in source.glob("*.ts")}
    for name, path in names.items():
        private_write(destination / name, path.read_text(), replace=True)
    for stale in destination.iterdir():
        if stale.name not in names:
            stale.unlink()


def json_write(path, value, *, replace=False):
    private_write(path, json.dumps(value, indent=2) + "\n", replace=replace)


def settings(*, create=True):
    private_dir(STATE, create=create)
    config = json.loads(private_read(STATE / "environment.json"))
    saved = parse_port_offset(config.get("port_offset", 0), "saved port_offset")
    if saved != PORT_OFFSET:
        raise RuntimeError(f"ENGINEER_PORT_OFFSET={PORT_OFFSET} differs from the saved "
                           f"port_offset {saved}; unset it or rerun setup in a fresh environment")
    return config


def host_git_settings(host_config=None):
    host_config = (Path.home() / ".gitconfig") if host_config is None else Path(host_config)
    values = {}
    if not host_config.is_file():
        return values
    try:
        section = ""
        for raw_line in host_config.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip().split()[0].lower()
                continue
            if "=" in line and section in ("user", "http"):
                key, value = (part.strip() for part in line.split("=", 1))
                if value:
                    values[f"{section}.{key.lower()}"] = value
    except OSError:
        return {}
    return values


def seed_isolated_gitconfig(home=None, *, host_config=None):
    home = (STATE / "home") if home is None else Path(home)
    private_dir(home)
    path = home / ".gitconfig"
    existing = private_read(path) if (path.exists() or path.is_symlink()) else ""
    host = host_git_settings(host_config)
    blocks = []
    if "[http]" not in existing and host.get("http.sslcainfo"):
        blocks.append(f"[http]\n\tsslCAinfo = {host['http.sslcainfo']}\n")
    if "[user]" not in existing and host.get("user.name") and host.get("user.email"):
        blocks.append(
            f"[user]\n\tname = {host['user.name']}\n\temail = {host['user.email']}\n"
        )
    if '[credential "https://github.com"]' not in existing:
        blocks.append(
            '[credential "https://github.com"]\n'
            "\thelper = \n"
            f"\thelper = !{GH_BINARY} auth git-credential\n"
            '[credential "https://gist.github.com"]\n'
            "\thelper = \n"
            f"\thelper = !{GH_BINARY} auth git-credential\n"
        )
    if blocks:
        updated = existing + ("" if not existing or existing.endswith("\n") else "\n") + "".join(blocks)
        private_write(path, updated, replace=True)
    git_config_dir = home / ".config/git"
    private_dir(home / ".config")
    private_dir(git_config_dir)
    ignore_path = git_config_dir / "ignore"
    existing_ignore = private_read(ignore_path) if (ignore_path.exists() or ignore_path.is_symlink()) else ""
    required_ignores = ("/AGENTS.override.md", "/.superpowers/", "/.local/", "/.roborev/")
    missing_ignores = [entry for entry in required_ignores if entry not in existing_ignore.splitlines()]
    if missing_ignores:
        updated_ignore = (
            existing_ignore
            + ("" if not existing_ignore or existing_ignore.endswith("\n") else "\n")
            + "\n".join(missing_ignores)
            + "\n"
        )
        private_write(ignore_path, updated_ignore, replace=True)


# TLS-inspecting corporate proxies re-sign traffic with a private CA that the OS trust store
# carries but venv pip (certifi), Node and httpx do not read unless told where it is.
CA_BUNDLE_VARIABLES = (
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PIP_CERT",
    "NODE_EXTRA_CA_CERTS", "AWS_CA_BUNDLE",
)

# When unset, these point at the system bundle (or the caller's SSL_CERT_FILE).
CA_BUNDLE_DEFAULTS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "PIP_CERT", "NODE_EXTRA_CA_CERTS")

PROXY_VARIABLES = tuple(name for base in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY")
                        for name in (base, base.lower()))

NODE_CA_OPTIONS = ("--use-openssl-ca", "--use-system-ca", "--use-bundled-ca")

LOOPBACK_NO_PROXY = (LOOPBACK, "localhost", "::1")


def network_environment(source=None):
    """CA bundle and proxy variables for child processes, from `source` (default os.environ)."""
    source = os.environ if source is None else source
    env = {name: source[name].strip() for name in CA_BUNDLE_VARIABLES + PROXY_VARIABLES
           if source.get(name, "").strip()}
    node_options = [option for option in source.get("NODE_OPTIONS", "").split()
                    if option in NODE_CA_OPTIONS]
    if node_options:
        env["NODE_OPTIONS"] = " ".join(node_options)
    bundle = env.get("SSL_CERT_FILE")
    if not bundle and host_setup_module().SYSTEM_CA_BUNDLE.is_file():
        bundle = str(host_setup_module().SYSTEM_CA_BUNDLE)
    if bundle:
        for name in CA_BUNDLE_DEFAULTS:
            env.setdefault(name, bundle)
    if any(name in env for name in PROXY_VARIABLES if "no_proxy" not in name.lower()):
        # Local services are never behind the proxy. Clients differ on which case wins, so a
        # lone NO_PROXY/no_proxy seeds both; a bypass-all "*" is left as is.
        seed = env.get("NO_PROXY") or env.get("no_proxy", "")
        for name in ("NO_PROXY", "no_proxy"):
            value = env.get(name, seed)
            if value.strip() != "*":
                entries = [entry for entry in value.split(",") if entry.strip()]
                entries += [host for host in LOOPBACK_NO_PROXY if host not in entries]
                value = ",".join(entries)
            env[name] = value
    return env


def base_environment(roborev_executable=None):
    home = STATE / "home"
    roborev_executable = roborev_binary() if roborev_executable is None else roborev_executable
    env = {
        "PATH": os.pathsep.join([str(GH_BINARY.parent), str(roborev_executable.parent),
                                str(RUNTIME_ROOT / "kata"), str(RUNTIME_ROOT / "agentsview"),
                                str(JQ_BINARY.parent), str(RTK_BINARY.parent), str(RUFF_BINARY.parent),
                                str(PYDEPS_DIR / "bin"), os.environ["PATH"], str(Path.home() / ".local/bin")]),
        "ENGINEER_RUNTIME_ROOT": str(RUNTIME_ROOT),
        "HOME": str(home),
        "USER": getpass.getuser(),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_RUNTIME_DIR": str(STATE / "runtime"),
        "TMPDIR": str(STATE / "tmp"),
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "LANG": "C.UTF-8",
        "TELEMETRY_ENABLED": "0",
        "ROBOREV_TELEMETRY_ENABLED": "0",
        "KATA_TELEMETRY_ENABLED": "0",
        "AGENTSVIEW_TELEMETRY_ENABLED": "0",
        "ROBOREV_DATA_DIR": str(STATE / "roborev"),
        "KATA_HOME": str(STATE / "kata"),
        "KATA_SERVER": KATA_URL,
        "KENN_FORGE_API_URL": loopback(FORGE_PORT),
        "KENN_FORGE_HOME": str(STATE / "forge"),
        "AGENTSVIEW_DATA_DIR": str(STATE / "agentsview"),
        "AGENTSVIEW_NO_DAEMON": "1",
        "PI_CODING_AGENT_DIR": str(STATE / "pi"),
        "PI_OFFLINE": "1",
        "GH_CONFIG_DIR": str(STATE / "gh"),
        "GH_PROMPT_DISABLED": "1",
        # RTK compresses Pi's bash output; its tracking database stays private.
        "RTK_TELEMETRY_DISABLED": "1",
        "RTK_DB_PATH": str(STATE / "rtk/history.db"),
    }
    if os.environ.get("ENGINEER_DISABLE_RTK", "").strip() == "1":
        env["ENGINEER_DISABLE_RTK"] = "1"  # the caller's opt-out reaches Pi
    if os.environ.get("ENGINEER_DISABLE_RUFF_GATE", "").strip() == "1":
        env["ENGINEER_DISABLE_RUFF_GATE"] = "1"  # the caller's opt-out reaches Pi
    env.update(network_environment())
    if PYDEPS_DIR.is_dir():
        existing_py = os.environ.get("PYTHONPATH", "").strip()
        env["PYTHONPATH"] = f"{PYDEPS_DIR}{os.pathsep}{existing_py}" if existing_py else str(PYDEPS_DIR)
    return env


def verify_pi(config, *, env=None):
    executable = config["pi_executable"]
    result = subprocess.run([executable, "--version"], env=base_environment() if env is None else env,
                            text=True, capture_output=True, check=True, timeout=15)
    if result.stdout.strip() != PI_VERSION:
        raise RuntimeError(f"expected Pi {PI_VERSION}; update the local setup deliberately")
    return executable


DEV_TOOL_MCP_SERVERS = (KATA_MCP_SERVER, FORGE_MCP_SERVER) = ("kata", "kenn-forge")

# Key order of a written MCP server block (kept so an existing file is rewritten byte for byte).
MCP_FIELD_ORDER = ("type", "command", "args", "url", "exposure", "timeout", "env", "tools")


def dev_tool_mcp_servers(extras):
    """The Kata and Forge MCP server blocks shared by Pi and Copilot.

    ``extras`` adds each client's own fields per server (Pi: exposure, timeout; Copilot: tools).
    """
    core = {
        KATA_MCP_SERVER: {"command": str(RUNTIME_ROOT / "kata/kata"), "args": ["mcp", "serve"],
                          "env": {"KATA_SERVER": KATA_URL}},
        FORGE_MCP_SERVER: {"type": "http", "url": loopback(FORGE_MCP_PORT, "/mcp")},
    }
    merged = {name: {**block, **extras.get(name, {})} for name, block in core.items()}
    return {name: {key: block[key] for key in MCP_FIELD_ORDER if key in block} for name, block in merged.items()}


def _load_mcp_config(path):
    """Load an MCP JSON file and return ``(document, dict(mcpServers))``."""
    if not path.exists():
        return {}, {}
    mcp = json.loads(private_read(path))
    if not isinstance(mcp, dict) or not isinstance(mcp.get("mcpServers", {}), dict):
        raise RuntimeError(f"invalid saved MCP settings; inspect {path} first")
    return mcp, dict(mcp.get("mcpServers", {}))


def roborev_binary():
    marker = STATE / "roborev-service.json"
    if marker.exists():
        saved = json.loads(private_read(marker))
        if "binary" in saved:
            binary = Path(saved["binary"])
            if not binary.is_absolute():
                raise RuntimeError("saved roborev binary must be an absolute path")
            return binary
    return RUNTIME_ROOT / "roborev/bin/roborev"


def host_setup_module():
    """Import scripts/host_setup.py even when this file was loaded by path from elsewhere."""
    scripts = str(Path(__file__).resolve().parent)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import host_setup
    return host_setup

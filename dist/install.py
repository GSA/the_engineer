#!/usr/bin/env python3
"""Install the local engineering platform without copying private runtime state."""

import argparse
import contextlib
import fcntl
import importlib.util
import datetime
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
PI_VERSION = "1.11.0"
PROJECTS = ("forge", "kata", "roborev", "agentsview", "superpowers")
MANAGED_SERVICES = ("kata", "agentsview", "roborev", "forge")
# Without the developer tools (Forge, Kata, roborev) only the AgentsView usage dashboard runs.
BASIC_SERVICES = ("agentsview",)
BUILD_ORDER = ("roborev", "kata", "agentsview", "forge")
KATA_DAEMON_NAME = "local"
DEFAULT_PORTS = {"kata": 17777, "forge": 18091, "roborev_web": 17374, "agentsview": 18080}
KATA_DAEMON_URL = f"http://127.0.0.1:{DEFAULT_PORTS['kata']}"
REQUIRED_FILES = (
    ".gitmodules", "scripts/bootstrap-sources.sh", "scripts/bootstrap-toolchains.sh",
    "scripts/build.sh", "scripts/local_env.py", "scripts/toolchain.env",
    "scripts/service_binaries.py", "scripts/service-releases.json",
)
TOOLS = {
    "bash": "bash",
    "git": "git",
    "curl": "curl",
    "tar": "tar",
    "sha256sum": "coreutils",
    "install": "coreutils",
    "diff": "diffutils",
    "make": "build-essential",
    "cc": "build-essential libc6-dev",
    "node": "Node.js >=24.11.0 (use an approved installation method)",
    "npm": "npm compatible with your Node.js installation",
    "tmux": "tmux",
    "rg": "ripgrep",
    "fd": "fd-find, then expose Ubuntu's fdfind as fd: "
          "mkdir -p \"$HOME/.local/bin\" && ln -s /usr/bin/fdfind \"$HOME/.local/bin/fd\"",
    "pi": f"Pi {PI_VERSION}: npm install --prefix \"$HOME/.local/engineer-pi\" "
          f"@earendil-works/pi-coding-agent@{PI_VERSION}; "
          "then add $HOME/.local/engineer-pi/node_modules/.bin to PATH",
}


def capture(command, *, cwd=None, timeout=30, empty_failure_ok=False):
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, timeout=timeout)
    silent = not (result.stdout.strip() or result.stderr.strip())
    if result.returncode and not (empty_failure_ok and result.returncode == 1 and silent):
        raise RuntimeError(f"{command[0]} failed (exit {result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


def run(command, *, cwd, env=None):
    subprocess.run(command, cwd=cwd, check=True, env=env)


GOPROXY_DEFAULT = "https://proxy.golang.org|direct"


class Receipt:
    """Secret-free elapsed/hands-on timing and fix record for one installer run."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.started = time.time()
        self.phases = []
        self.hands_on_seconds = 0.0
        self.manual_fixes = []
        self.applied_defaults = []
        self.submodule_mirrors = {}

    @contextlib.contextmanager
    def phase(self, name):
        begin = time.monotonic()
        entry = {"name": name, "status": "ok"}
        self.phases.append(entry)
        try:
            yield
        except BaseException as error:
            entry["status"] = "failed"
            entry["error"] = str(error)[:300]
            raise
        finally:
            entry["seconds"] = round(time.monotonic() - begin, 3)

    def default(self, name):
        if name not in self.applied_defaults:
            self.applied_defaults.append(name)

    def document(self, checkout, outcome, **context):
        finished = time.time()
        try:
            revision = capture(["git", "-C", str(checkout), "rev-parse", "HEAD"])
        except (RuntimeError, OSError, subprocess.SubprocessError):
            revision = None
        try:
            pins = {name: sha for name, (sha, _url) in submodule_pins(checkout).items()}
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pins = {}
        stamp = lambda value: datetime.datetime.fromtimestamp(
            value, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "schema": "engineer.install-receipt/v1", "outcome": outcome,
            "started_at": stamp(self.started), "finished_at": stamp(finished),
            "elapsed_seconds": round(finished - self.started, 3),
            "hands_on_seconds": round(self.hands_on_seconds, 3),
            "hands_on_note": "interactive prompt wait only; add other manual time with --record-fix",
            "phases": self.phases, "manual_fixes": self.manual_fixes,
            "applied_defaults": self.applied_defaults,
            "submodule_mirrors": self.submodule_mirrors,
            "platform_revision": revision, "submodule_pins": pins, **context,
        }

    def write(self, checkout, outcome, **context):
        if (checkout / ".local").is_dir():
            directory = checkout / ".local/install-receipts"
        else:  # failure before the checkout exists: a private per-user fallback
            directory = Path(tempfile.gettempdir()) / f"engi-install-receipts-{os.getuid()}"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        name = datetime.datetime.fromtimestamp(self.started, datetime.timezone.utc).strftime(
            "install-%Y%m%dT%H%M%SZ.json")
        path = directory / name
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(self.document(checkout, outcome, **context), stream, indent=2)
            stream.write("\n")
        return path


RECEIPT = Receipt()


def build_environment():
    """Child environment for source/build steps.

    Go's default ``proxy,direct`` list falls back to the source repository only on
    404/410. Behind a TLS-intercepting proxy ``go.kenn.io`` answers 403, so an
    unset GOPROXY uses ``|direct`` (fall back on any error). An explicit value wins.
    """
    environment = dict(os.environ)
    if "GOPROXY" not in environment:
        environment["GOPROXY"] = GOPROXY_DEFAULT
        RECEIPT.default(f"GOPROXY={GOPROXY_DEFAULT}")
    return environment


def check_c_toolchain():
    with tempfile.TemporaryDirectory(prefix="engi-c-preflight-") as directory:
        source = Path(directory) / "probe.c"
        source.write_text(
            "#include <stdlib.h>\n#include <stdio.h>\n#include <pthread.h>\n"
            "#include <dlfcn.h>\n#include <math.h>\nint main(void) { return 0; }\n"
        )
        capture(["cc", str(source), "-o", str(Path(directory) / "probe"),
                 "-pthread", "-ldl", "-lm"])


def check_python_venv():
    with tempfile.TemporaryDirectory(prefix="engi-python-venv-preflight-") as directory:
        environment = Path(directory) / "venv"
        capture([sys.executable, "-m", "venv", str(environment)], timeout=60)
        pip = environment / "bin/pip"
        if not pip.is_file() or not os.access(pip, os.X_OK):
            raise RuntimeError("virtual environment did not contain an executable pip")
        capture([str(pip), "--version"])


def librarian_binding(corpus, executable=None, reader=None, root=None, selection=None):
    explicit = (executable, root)
    # Only a legacy release takes its reader CLI as an argument; the current
    # toolkit loads that module from the selected root.
    if any(value is not None for value in (*explicit, reader, selection)) and not all(explicit):
        raise RuntimeError("--librarian-executable and --librarian-root must be supplied together")
    if all(explicit):
        root = root.expanduser().resolve()
        selection = selection.expanduser().resolve() if selection is not None else None
        if selection is not None and not selection.is_relative_to(root):
            raise RuntimeError("--librarian-selection must stay within --librarian-root")
        return (executable.expanduser().resolve(),
                reader.expanduser().resolve() if reader is not None else None, root, selection)
    return (corpus / "tools/context-mcp/.venv/bin/qualified-context-mcp",
            corpus / "tools/context-index/context_index.py", corpus, None)


def prerequisites(corpus, librarian_executable=None, librarian_reader=None,
                  librarian_root=None, librarian_selection=None):
    errors = []
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        errors.append("This release supports Linux x86_64 only (Ubuntu/WSL).")
    missing = {tool for tool in TOOLS if shutil.which(tool) is None}
    errors.extend(f"Missing {tool}; install: {TOOLS[tool]}" for tool in TOOLS if tool in missing)
    if sys.version_info < (3, 14):
        errors.append("Python 3.14+ is required; use Ubuntu 26.04+ or an approved newer Python.")
    else:
        try:
            check_python_venv()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            errors.append(f"Python cannot create a pip-enabled venv; install python3-venv: {error}")
    if importlib.util.find_spec("PIL") is None:
        errors.append("Pillow is required for demo walkthrough GIFs; install python3-pil "
                      "(Ubuntu/Debian) for the system python3.")
    if "node" not in missing:
        try:
            version = capture(["node", "--version"])
            match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", version)
            if not match or tuple(map(int, match.groups())) < (24, 11, 0):
                errors.append(f"Node.js >=24.11.0 is required; found {version}.")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            errors.append(f"Cannot run Node.js: {error}")
    if "pi" not in missing:
        try:
            version = capture(["pi", "--version"])
            if version != PI_VERSION:
                errors.append(f"Pi {PI_VERSION} is required; found {version}. {TOOLS['pi']}")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            errors.append(f"Cannot run Pi: {error}")
    if "cc" not in missing:
        try:
            check_c_toolchain()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            errors.append(f"C headers/linker unavailable; install build-essential libc6-dev: {error}")
    certificates = ssl.get_default_verify_paths()
    if not certificates.cafile and not certificates.capath:
        errors.append("No system TLS trust store found; install ca-certificates.")
    if corpus is None and librarian_executable is None:
        return errors
    server, reader, root, selection = librarian_binding(
        corpus, librarian_executable, librarian_reader, librarian_root, librarian_selection)
    for path in (server, reader, selection):
        if path is not None and (not path.is_file() or not os.access(path, os.R_OK)):
            errors.append(f"Missing readable Librarian prerequisite: {path}")
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        errors.append(f"Missing readable and searchable Librarian prerequisite: {root}")
    if server.is_file():
        if not os.access(server, os.X_OK):
            errors.append(f"Librarian server is not executable: {server}")
        else:
            try:
                capture([str(server), "--help"])
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
                errors.append(f"Librarian runtime/dependencies unavailable: {error}")
    return errors


def write_failure_receipt(checkout, error):
    try:
        print(f"Failure receipt: {RECEIPT.write(checkout, 'failed', error=error[:500])}", file=sys.stderr)
    except OSError:
        pass


def parse_mirrors(values):
    mirrors = {}
    for value in values:
        name, separator, url = value.partition("=")
        if not separator or name not in PROJECTS or not url:
            raise RuntimeError(f"--submodule-mirror expects NAME=URL with NAME in {', '.join(PROJECTS)}.")
        if name in mirrors:
            raise RuntimeError(f"--submodule-mirror repeats {name}.")
        validate_source(url)
        mirrors[name] = url
    return mirrors


def validate_source(source):
    if source.startswith("-") or any(char in source for char in "\n\r\x00"):
        raise RuntimeError("Invalid source repository path/URL.")
    if re.match(r"[^/]*:[^/]*@", source) and "://" not in source:
        raise RuntimeError("Do not embed credentials in repository URLs; use approved Git authentication.")
    url = urlsplit(source)
    if url.scheme in ("https", "http", "ssh"):
        if url.password or url.query or url.fragment or (
                url.scheme in ("http", "https") and url.username):
            raise RuntimeError("Do not embed credentials in repository URLs; use approved Git authentication.")
        if url.scheme == "http":
            raise RuntimeError("Use HTTPS or SSH for repository downloads.")
    elif "://" in source:
        raise RuntimeError("Use HTTPS, SSH or a local Git repository for the source.")


def validate_checkout(checkout, revision):
    if any(not (checkout / path).is_file() for path in REQUIRED_FILES):
        raise RuntimeError(f"Not an engineering platform checkout: {checkout}; refusing to overwrite it.")
    top = Path(capture(["git", "-C", str(checkout), "rev-parse", "--show-toplevel"])).resolve()
    if top != checkout:
        raise RuntimeError(f"Not an independent platform checkout: {checkout}")
    if revision and capture(["git", "-C", str(checkout), "rev-parse", "HEAD"]) != revision:
        raise RuntimeError("Existing checkout has another revision; select another directory or migrate manually.")


def acquire_checkout(checkout, source, revision):
    if revision and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError("--revision must be a full, lowercase 40-character Git commit SHA.")
    if source:
        validate_source(source)
    if not checkout.exists():
        if not source or not revision:
            raise RuntimeError("A new checkout requires both --source and --revision; no repository URL is assumed.")
        checkout.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--template=", "--no-checkout", "--", source, str(checkout)],
            cwd=checkout.parent)
        run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(checkout),
             "checkout", "--detach", revision], cwd=checkout.parent)
    validate_checkout(checkout, revision)
    return checkout


def check_submodules(checkout):
    for project in PROJECTS:
        path = checkout / project
        if not (path / ".git").exists():
            continue
        changed = capture(["git", "-C", str(path), "status", "--porcelain", "--ignore-submodules=none"])
        if changed:
            raise RuntimeError(f"{project} has local changes; preserve them before installing/updating.")


def submodule_pins(checkout):
    """Return {project: (gitlink commit, URL)} for the checkout's pinned repositories."""
    pins = {}
    for project in PROJECTS:
        listing = capture(["git", "-C", str(checkout), "ls-tree", "HEAD", "--", project])
        fields = listing.split()
        if len(fields) < 3 or fields[0] != "160000":
            continue
        url = capture(["git", "config", "-f", str(checkout / ".gitmodules"), "--get",
                       f"submodule.{project}.url"])
        pins[project] = (fields[2], url)
    return pins


def _is_local_path(source):
    return "://" not in source and not re.match(r"[^/]+@[^/]+:", source)


def source_environment(checkout, mirrors, base=None):
    """Environment redirecting pinned submodule URLs to explicit mirrors.

    Uses git's ``url.<mirror>.insteadOf`` through GIT_CONFIG_* so the tracked
    ``.gitmodules`` and the checkout's configuration stay untouched (the pinned
    ``submodule sync`` would otherwise reset a per-checkout override).
    """
    environment = dict(os.environ if base is None else base)
    if not mirrors:
        return environment
    pins = submodule_pins(checkout)
    entries = []
    for name, mirror in mirrors.items():
        if name not in pins:
            raise RuntimeError(f"--submodule-mirror names an unpinned repository: {name}")
        entries.append((f"url.{mirror}.insteadOf", pins[name][1]))
        if _is_local_path(mirror):
            entries.append(("protocol.file.allow", "always"))
    count = int(environment.get("GIT_CONFIG_COUNT", "0") or 0)
    for offset, (key, value) in enumerate(entries):
        environment[f"GIT_CONFIG_KEY_{count + offset}"] = key
        environment[f"GIT_CONFIG_VALUE_{count + offset}"] = value
    environment["GIT_CONFIG_COUNT"] = str(count + len(entries))
    return environment


def pin_fetchable(checkout, project, sha, url, environment):
    """Whether the pinned commit exists locally or is fetchable from ``url``."""
    submodule = checkout / project
    if (submodule / ".git").exists():
        probe = subprocess.run(["git", "-C", str(submodule), "cat-file", "-e", f"{sha}^{{commit}}"],
                               capture_output=True)
        if probe.returncode == 0:
            return True, "present locally"
    with tempfile.TemporaryDirectory(prefix="engi-pin-probe-") as directory:
        try:
            capture(["git", "init", "--quiet", "--bare", "--template=", directory])
            # Commit and trees only, depth 1: enough to prove the pin is fetchable.
            filtering = [] if _is_local_path(url) else ["--filter=blob:none"]
            result = subprocess.run(
                ["git", f"--git-dir={directory}", "fetch", "--quiet", "--no-tags", "--depth=1", *filtering,
                 "--", url, sha], capture_output=True, text=True, timeout=180, env=environment)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            return False, str(error)
    return result.returncode == 0, result.stderr.strip().splitlines()[-1] if result.stderr.strip() else ""


def check_submodule_pins(checkout, mirrors=None):
    """Return one diagnostic per pinned repository whose commit cannot be fetched."""
    mirrors = mirrors or {}
    if not (checkout / ".gitmodules").is_file() or not (checkout / ".git").exists():
        return []
    environment = source_environment(checkout, mirrors)
    errors = []
    for project, (sha, url) in submodule_pins(checkout).items():
        ok, detail = pin_fetchable(checkout, project, sha, url, environment)
        if ok:
            continue
        source = mirrors.get(project, url)
        errors.append(
            f"Pinned {project} commit {sha[:8]} is not fetchable from {source}"
            f"{f' ({detail})' if detail else ''}. A clean host cannot reproduce this pin. "
            f"Owner decision needed: publish the commit to an approved remote (for example "
            f"'git -C {project} push APPROVED_REMOTE_URL {sha}:refs/heads/APPROVED_BRANCH') and rerun "
            f"with --submodule-mirror {project}=APPROVED_REMOTE_URL, or move the gitlink to a "
            f"published commit. Nothing was published or reset by this installer.")
    return errors


def _check_native_kata_directory(path):
    if path.is_symlink():
        raise RuntimeError(f"Native Kata path is a symlink; resolve it explicitly: {path}")
    if path.exists() and not path.is_dir():
        raise RuntimeError(f"Native Kata path is not a directory: {path}")


def _loopback_daemon_identity(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        return None
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or port is None
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")):
        return None
    return parsed.scheme, parsed.hostname, port


def _write_native_kata_config(path, contents, mode):
    fd, temporary = tempfile.mkstemp(prefix=".config.toml.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_symlink():
            raise RuntimeError(f"Native Kata config became a symlink; refusing to replace it: {path}")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _verify_existing_kata_link(link, binary):
    if link.is_symlink():
        try:
            if link.resolve(strict=True) != binary:
                raise RuntimeError(f"A different Kata binary already owns {link}; resolve it explicitly.")
        except FileNotFoundError as error:
            raise RuntimeError(f"A broken Kata symlink already exists at {link}; resolve it explicitly.") from error
    elif link.exists():
        raise RuntimeError(f"A different Kata binary already exists at {link}; resolve it explicitly.")


def _read_native_kata_config(config_path):
    config_exists = config_path.exists() or config_path.is_symlink()
    if config_path.is_symlink():
        raise RuntimeError(f"Native Kata config is a symlink; resolve it explicitly: {config_path}")
    if config_exists and not config_path.is_file():
        raise RuntimeError(f"Native Kata config is not a regular file: {config_path}")
    if not config_exists:
        return False, "", {}
    try:
        config_text = config_path.read_text(encoding="utf-8")
        return True, config_text, tomllib.loads(config_text)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise RuntimeError(f"Cannot safely read native Kata config {config_path}: {error}") from error


def _select_kata_daemon_config(config, config_text, config_path, url):
    entries = config.get("daemon", [])
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise RuntimeError(f"Native Kata config has an invalid daemon catalog: {config_path}")
    expected_identity = _loopback_daemon_identity(url)
    if expected_identity is None:
        raise RuntimeError(f"Installer Kata endpoint must be a loopback URL: {url}")

    active_present = "active_daemon" in config
    active_name = config.get("active_daemon")
    if active_present and not isinstance(active_name, str):
        raise RuntimeError(f"Native Kata config has an invalid active_daemon: {config_path}")
    if active_name and active_name.strip():
        selected = [entry for entry in entries if entry.get("name") == active_name]
        if (len(selected) == 1 and not selected[0].get("local", False)
                and _loopback_daemon_identity(selected[0].get("url")) == expected_identity):
            return True, config_text
        raise RuntimeError(
            f"Native Kata config selects a different or ambiguous active Kata daemon "
            f"({active_name!r}); resolve it explicitly: {config_path}"
        )

    matching = [entry for entry in entries if _loopback_daemon_identity(entry.get("url")) == expected_identity]
    if len(matching) > 1 or any(entry.get("local", False) for entry in matching):
        raise RuntimeError(f"Native Kata config has conflicting loopback daemon identities: {config_path}")
    if matching:
        selected_name = matching[0].get("name")
        if not isinstance(selected_name, str) or not selected_name.strip():
            raise RuntimeError(f"Native Kata config has an unnamed loopback daemon: {config_path}")
        add_entry = False
    else:
        if any(entry.get("name") == KATA_DAEMON_NAME for entry in entries):
            raise RuntimeError(f"Native Kata daemon name {KATA_DAEMON_NAME!r} is already in use: {config_path}")
        selected_name = KATA_DAEMON_NAME
        add_entry = True

    if active_present:
        empty_active = re.compile(r"""(?m)^([ \t]*active_daemon[ \t]*=[ \t]*)(?:""|'')([ \t]*(?:#.*)?)$""")
        config_text, replaced = empty_active.subn(
            lambda match: f"{match.group(1)}{json.dumps(selected_name)}{match.group(2)}",
            config_text,
            count=1,
        )
        if not replaced:
            raise RuntimeError(
                f"Cannot safely select a daemon from empty active_daemon in {config_path}; resolve it explicitly."
            )
    else:
        config_text = f"active_daemon = {json.dumps(selected_name)}\n\n{config_text}"
    if add_entry:
        separator = "" if not config_text else ("" if config_text.endswith("\n\n") else "\n")
        config_text += (
            f"{separator}[[daemon]]\n"
            f"name = {json.dumps(selected_name)}\n"
            f"url = {json.dumps(url)}\n"
        )
    return False, config_text


def provision_native_kata_client(checkout, home=None, url=None):
    url = KATA_DAEMON_URL if url is None else url
    checkout = Path(checkout).resolve()
    home = Path(home or Path.home()).expanduser().resolve()
    binary = checkout / "kata/kata"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError(f"Build did not produce an executable Kata binary: {binary}")
    binary = binary.resolve(strict=True)

    local_dir = home / ".local"
    bin_dir = local_dir / "bin"
    kata_dir = home / ".kata"
    link = bin_dir / "kata"
    config_path = kata_dir / "config.toml"
    for directory in (home, local_dir, bin_dir, kata_dir):
        _check_native_kata_directory(directory)

    _verify_existing_kata_link(link, binary)
    config_exists, original_config_text, config = _read_native_kata_config(config_path)
    already_configured, config_text = _select_kata_daemon_config(config, original_config_text, config_path, url)

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    local_dir.mkdir(mode=0o755, exist_ok=True)
    bin_dir.mkdir(mode=0o755, exist_ok=True)
    kata_dir.mkdir(mode=0o700, exist_ok=True)
    if not link.is_symlink() and not link.exists():
        link.symlink_to(binary)
    if not already_configured and config_text != original_config_text:
        mode = stat.S_IMODE(config_path.stat().st_mode) if config_exists else 0o600
        _write_native_kata_config(config_path, config_text, mode)
    print(f"Native Kata CLI: {link}")
    print(f"Native Kata client config: {config_path}")


def _roborev_links(checkout, home):
    checkout = Path(checkout).resolve()
    home = Path(home or Path.home()).expanduser().resolve()
    return ((home / ".local/bin/roborev", checkout / "roborev/bin/roborev"),
            (home / ".roborev", checkout / ".local/environment/roborev"))


def check_native_roborev_client(checkout, home=None):
    """Refuse a foreign roborev CLI or data directory before any change."""
    for link, target in _roborev_links(checkout, home):
        if link.is_symlink():
            if link.resolve() != target.resolve():
                raise RuntimeError(f"A different roborev link already owns {link}; resolve it explicitly.")
        elif link.exists():
            raise RuntimeError(f"A different roborev path already exists at {link}; resolve it explicitly.")


def provision_native_roborev_client(checkout, home=None):
    check_native_roborev_client(checkout, home)
    for link, target in _roborev_links(checkout, home):
        if not target.exists():
            raise RuntimeError(f"Missing roborev install target: {target}")
        link.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        if not link.is_symlink():
            link.symlink_to(target)
        print(f"Native roborev link: {link} -> {target}")


def selected_services(dev_tools=True):
    return MANAGED_SERVICES if dev_tools else BASIC_SERVICES


def service_choice(choice, services=MANAGED_SERVICES):
    if choice != "ask":
        return choice
    if not sys.stdin.isatty():
        print("Noninteractive input: services remain manual; use --services user for explicit opt-in.")
        return "manual"
    asked = time.monotonic()
    try:
        answer = input(
            f"Enable AND start all {len(services)} Ubuntu user services now? [y/N] "
        ).strip().lower()
    finally:
        RECEIPT.hands_on_seconds += time.monotonic() - asked
    if answer in ("y", "yes"):
        return "user"
    if answer in ("", "n", "no"):
        return "manual"
    raise RuntimeError("Answer yes or no for service registration; no services were changed.")


def check_user_services(checkout, services=MANAGED_SERVICES):
    for tool in ("systemctl", "systemd-analyze"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} is required for user services; use --services manual instead.")
    capture(["systemctl", "--user", "show-environment"])
    for project in services:
        unit = f"engineer-{project}.service"
        # systemctl exits 1 with no output when no unit file matches (a fresh host).
        listed = capture(["systemctl", "--user", "list-unit-files", "--no-legend", "--no-pager", unit],
                         empty_failure_ok=True)
        if not listed:
            continue
        fragment = capture(["systemctl", "--user", "show", unit, "--property=FragmentPath", "--value"])
        expected = checkout / ".local/environment/systemd" / unit
        if not fragment or Path(fragment).resolve() != expected:
            raise RuntimeError(f"{unit} belongs to another installation; use manual services or migrate it explicitly.")


def service_ports(environment):
    return {"kata": environment.KATA_PORT, "forge": environment.FORGE_PORT,
            "roborev_web": environment.ROBOREV_WEB_PORT, "agentsview": environment.AGENTSVIEW_PORT}


def load_environment(checkout):
    spec = importlib.util.spec_from_file_location("engi_install_environment",
                                               checkout / "scripts/local_env.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install(checkout, corpus, choice, librarian_executable=None,
            librarian_reader=None, librarian_root=None, librarian_selection=None,
            provider=None, repos=(), mirrors=None, guided=False, dev_tools=True,
            librarian_mcp_name=None):
    mirrors = mirrors or {}
    services = selected_services(dev_tools)
    environment = load_environment(checkout)
    if environment.PI_VERSION != PI_VERSION:
        raise RuntimeError("Installer/runtime Pi pins differ; use dist from the selected platform revision.")
    if set(environment.SERVICE_PORTS) != set(MANAGED_SERVICES):
        raise RuntimeError("Installer/runtime services differ; use dist from the selected platform revision.")
    if dev_tools:
        environment.check_ports()
        check_native_roborev_client(checkout)
    else:
        environment.check_ports([port for name in services for port in environment.SERVICE_PORTS[name]])
    check_submodules(checkout)
    with RECEIPT.phase("pin-preflight"):
        pin_errors = check_submodule_pins(checkout, mirrors)
        if pin_errors:
            raise RuntimeError("\n".join(pin_errors))
    RECEIPT.submodule_mirrors = dict(mirrors)
    child = source_environment(checkout, mirrors, build_environment())
    print("\nInitializing repositories at the platform's exact gitlink revisions...")
    with RECEIPT.phase("sources"):
        run(["bash", "scripts/bootstrap-sources.sh"], cwd=checkout, env=child)
    print("\nInstalling workspace-local Go/Bun/GitHub CLI/jq/RTK toolchains...")
    with RECEIPT.phase("toolchains"):
        run(["bash", "scripts/bootstrap-toolchains.sh"], cwd=checkout, env=child)
    print("\nInstalling service binaries (pinned releases; source builds only where unpinned)...")
    with RECEIPT.phase("build"):
        run([sys.executable, "scripts/service_binaries.py", "install",
             *(name for name in BUILD_ORDER if name in services)], cwd=checkout, env=child)
    forge = checkout / "forge/kenn-forge"
    binaries = {"forge": forge, "roborev": checkout / "roborev/bin/roborev",
                "kata": checkout / "kata/kata", "agentsview": checkout / "agentsview/agentsview"}
    for name in ("forge", "roborev", "kata", "agentsview"):
        binary = binaries[name]
        if name in services and (not binary.is_file() or not os.access(binary, os.X_OK)):
            raise RuntimeError(f"Build did not produce an executable: {binary}")
    if dev_tools:
        provision_native_kata_client(checkout, url=environment.KATA_URL)
    command = [sys.executable, str(checkout / "scripts/local_env.py")]
    print("\nCreating missing private configuration; existing settings are preserved...")
    setup_command = [*command, "setup", *(["--forge-binary", str(forge)] if dev_tools else ["--without-dev-tools"])]
    if corpus is not None:
        setup_command.extend(["--corpus", str(corpus)])
    if librarian_executable is not None:
        setup_command.extend(["--librarian-executable", str(librarian_executable)])
        if librarian_reader is not None:
            setup_command.extend(["--librarian-reader", str(librarian_reader)])
        setup_command.extend(["--librarian-root", str(librarian_root)])
        if librarian_selection is not None:
            setup_command.extend(["--librarian-selection", str(librarian_selection)])
    if librarian_mcp_name is not None:
        setup_command.extend(["--librarian-mcp-name", str(librarian_mcp_name)])
    run(setup_command, cwd=checkout)
    run([*command, "configure-private-pi-tracking"], cwd=checkout)
    run([*command, "configure-agentsview-pricing"], cwd=checkout)
    run([*command, "install-pi-extensions"], cwd=checkout)
    if dev_tools:
        provision_native_roborev_client(checkout)
    if provider is not None:
        provider_command = [*command, "configure-provider", "--base-url", provider["base_url"],
                            "--api", provider["api"], "--model", provider["model"]]
        if provider.get("review_model"):
            provider_command.extend(["--review-model", provider["review_model"]])
        run(provider_command, cwd=checkout)
    mcp_list = [sys.executable, str(checkout / "scripts/pi-local.py"), "mcp", "list"]
    node = Path(shutil.which("node")).resolve()
    if not guided:
        instructions(checkout, node, service_ports(environment), provider is not None, repos, services)
    if choice == "user":
        print("\nEnabling and starting explicitly selected user services...")
        for name in services:
            run([*command, f"install-{name}-service"], cwd=checkout)
        print("User services are enabled and responsive. They start with your user manager/login.")
        print("Boot without login requires administrator-approved lingering; it was NOT enabled here.")
        for repo in repos:
            print(f"\nInitializing {repo}: Forge, roborev hooks, Kata binding and the protected-branch guard...")
            run([*command, "init-repo", str(repo)], cwd=checkout)
        if dev_tools:
            # Pi's kata MCP server binds to the checkout's committed .kata.toml project,
            # which a fresh Kata daemon has not registered yet (idempotent when it has).
            run([str(checkout / "kata/kata"), "init"], cwd=checkout)
            # The kata and kenn-forge MCP servers connect only once their services run.
            run(mcp_list, cwd=checkout)
        run([*command, "status"], cwd=checkout)
    else:
        print("\nInstallation configured for manual startup; no services were started or registered.")
        print("After starting the services, check Pi's MCP servers with:")
        print("  " + shlex.join(mcp_list))


def manual_kata_command(checkout, kata_port=DEFAULT_PORTS["kata"]):
    env = Path("/usr/bin/env")
    if not env.is_file() or not os.access(env, os.X_OK):
        raise RuntimeError("Missing /usr/bin/env required to isolate the Kata process environment.")
    environment = {
        "HOME": str(Path.home()),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "KATA_HOME": str(checkout / ".local/environment/kata"),
        "KATA_DSN": str(checkout / ".local/environment/kata/kata.db"),
        "KATA_DB": "",
        "KATA_TELEMETRY_ENABLED": "0",
    }
    return [
        str(env), "-i",
        *(f"{key}={value}" for key, value in environment.items()),
        str(checkout / "kata/kata"), "daemon", "start", "--foreground",
        "--no-auto-token", "--listen", f"127.0.0.1:{kata_port}",
    ]


def instructions(checkout, node, ports=None, provider_configured=False, repos=(), services=MANAGED_SERVICES):
    ports = DEFAULT_PORTS if ports is None else ports
    command = [sys.executable, str(checkout / "scripts/local_env.py")]
    dev_tools = "forge" in services
    if dev_tools:
        print(f"\nNative Kata CLI: {Path.home() / '.local/bin/kata'}")
        print("  The installer does not edit shell startup files; add ~/.local/bin to PATH if needed.")
    print("\nManual startup (all dashboards in the foreground; Ctrl+C stops owned processes):")
    print("  " + shlex.join([*command, "run"]))
    print("Or run each service in a separate terminal:")
    for name in services:
        args = (manual_kata_command(checkout, ports["kata"]) if name == "kata"
                else [*command, f"{name}-run"])
        if name in ("roborev", "forge"):
            args.extend(["--node-executable", str(node)])
        print("  " + shlex.join(args))
    print("Stop a supervisor from another terminal:")
    print("  " + shlex.join([*command, "stop"]))
    print("Independent user services are NOT stopped by that command. For each installed unit:")
    for name in services:
        print(f"  systemctl --user stop engineer-{name}.service")
    if dev_tools:
        kata_url = f"http://127.0.0.1:{ports['kata']}"
        print(f"\nNative Kata client selects {kata_url} by default.")
        print(f"\nDashboards: Forge http://127.0.0.1:{ports['forge']}/ | Kata {kata_url}/kata")
        print(f"roborev http://127.0.0.1:{ports['roborev_web']}/reviews | "
              f"AgentsView http://127.0.0.1:{ports['agentsview']}/")
    else:
        print(f"\nDashboard: AgentsView http://127.0.0.1:{ports['agentsview']}/")
    print("\nInteractive per-machine steps (credentials are never passed as arguments):")
    print("  " + shlex.join([*command, "set-key", "--private-only"]))
    if not provider_configured:
        print("  " + shlex.join([*command, "configure-provider",
                                 "--base-url", "APPROVED_URL", "--model", "APPROVED_MODEL",
                                 "--api", "openai-completions"]))
    print("  " + shlex.join([str(checkout / "scripts/gh-local.py"), "auth", "login",
                             "--hostname", "github.com", "--web", "--git-protocol", "https",
                             "--insecure-storage"]))
    if dev_tools:
        print("  systemctl --user restart engineer-forge.service")
    print("Then verify the host (read-only; exits nonzero listing each remaining step):")
    print("  " + shlex.join([*command, "accept",
                             *(arg for repo in repos for arg in ("--repo", str(repo)))]))


def _build_installer_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=ROOT, help="existing checkout or new clone destination")
    parser.add_argument("--source", help="approved platform Git URL/path; required for a new clone")
    parser.add_argument("--revision", help="exact platform commit for a new clone (never an implicit latest)")
    parser.add_argument("--librarian-corpus", "--corpus", dest="corpus", type=Path,
                        help="optional legacy Librarian corpus checkout; omit to install without Librarian")
    parser.add_argument("--librarian-executable", type=Path,
                        help="explicit Librarian MCP executable (requires root)")
    parser.add_argument("--librarian-reader", type=Path,
                        help="legacy release's trusted reader CLI (requires executable and root)")
    parser.add_argument("--librarian-root", type=Path,
                        help="explicit Librarian data root (requires executable)")
    parser.add_argument("--librarian-selection", type=Path,
                        help="optional selection manifest for the explicit Librarian binding")
    parser.add_argument("--librarian-mcp-name",
                        help="Librarian MCP server name (default: the-librarian, or preserve existing)")
    parser.add_argument("--check", action="store_true", help="check prerequisites; no downloads/config/service changes")
    parser.add_argument("--services", choices=("ask", "manual", "user"), default="ask")
    parser.add_argument("--register-repo", type=Path, action="append", default=[],
                        help="existing Git checkout to initialize with `local_env.py init-repo` "
                             "(Forge, roborev hooks, Kata binding, protected-branch guard; "
                             "repeatable; requires --services user)")
    parser.add_argument("--usai-base-url", help="approved USAi base URL (non-secret)")
    parser.add_argument("--usai-model", help="approved USAi coder model (requires --usai-base-url)")
    parser.add_argument("--usai-review-model", help="optional opposite-family roborev model")
    parser.add_argument("--usai-api", default="openai-completions",
                        choices=("openai-completions", "openai-responses", "anthropic-messages"))
    parser.add_argument("--submodule-mirror", action="append", default=[], metavar="NAME=URL",
                        help="owner-approved mirror for a pinned repository (for example "
                             "agentsview=URL) whose upstream remote lacks the pinned commit; "
                             "repeatable; the tracked .gitmodules is not changed")
    parser.add_argument("--without-dev-tools", action="store_true",
                        help="install Pi and the AgentsView usage dashboard only, without the developer "
                             "tools (Forge workspaces, Kata tasks, roborev reviews)")
    parser.add_argument("--guided", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--record-fix", action="append", default=[], metavar="TEXT",
                        help="note a manual fix or workaround in the install receipt (repeatable)")
    return parser


def _validate_installer_options(args):
    mirrors = parse_mirrors(args.submodule_mirror)
    repos = [repo.expanduser().resolve() for repo in args.register_repo]
    for repo in repos:
        if not (repo / ".git").exists():
            raise RuntimeError(f"--register-repo must be an existing Git checkout: {repo}")
    if (args.usai_base_url is None) != (args.usai_model is None) or (
            args.usai_review_model and args.usai_model is None):
        raise RuntimeError("--usai-base-url and --usai-model must be supplied together")
    if repos and args.services == "manual":
        raise RuntimeError("--register-repo needs running services; use --services user.")
    if repos and args.without_dev_tools:
        raise RuntimeError("--register-repo needs the developer tools; omit --without-dev-tools.")
    provider = None if args.usai_model is None else {
        "base_url": args.usai_base_url, "model": args.usai_model,
        "review_model": args.usai_review_model, "api": args.usai_api,
    }
    return mirrors, repos, provider


@contextlib.contextmanager
def _with_installer_lock(checkout):
    local = checkout / ".local"
    os.umask(0o077)
    local.mkdir(mode=0o700, exist_ok=True)
    info = local.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise RuntimeError("Expected an owned .local directory, not a symlink or shared writable path.")
    fd = os.open(local / "installer.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Expected an owned private regular installer.lock file (0600).")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another installer is using this checkout; wait for it to finish.") from error
        yield


def main(argv=None):
    args = _build_installer_parser().parse_args(argv)
    checkout = args.checkout.expanduser().resolve()
    corpus = args.corpus.expanduser().resolve() if args.corpus is not None else None
    RECEIPT.reset()
    RECEIPT.manual_fixes = list(args.record_fix)
    try:
        mirrors, repos, provider = _validate_installer_options(args)
        services = selected_services(not args.without_dev_tools)
        has_librarian = corpus is not None or args.librarian_executable is not None or args.librarian_root is not None
        server, reader, root, selection = (
            librarian_binding(
                corpus, args.librarian_executable, args.librarian_reader,
                args.librarian_root, args.librarian_selection,
            )
            if has_librarian else (None, None, None, None)
        )
        errors = (prerequisites(corpus, server, reader, root, selection)
                  if args.librarian_executable else prerequisites(corpus))
        if errors:
            for error in errors:
                print(f"ERROR: {error}", file=sys.stderr)
            print("Install the missing prerequisites, then rerun. No packages or services were changed.",
                  file=sys.stderr)
            if not args.check:
                write_failure_receipt(checkout, "; ".join(errors))
            return 1
        print("Host tools and C headers/linker prerequisites passed"
              + ("; Librarian is optional and not bound." if server is None
                 else ", including the Librarian executable."))
        if args.check:
            pin_errors = check_submodule_pins(checkout, mirrors)
            if pin_errors:
                for error in pin_errors:
                    print(f"ERROR: {error}", file=sys.stderr)
                return 1
            print("Pinned repositories are fetchable (or no checkout to probe yet).")
            print("Check only: source downloads, builds, configuration and services were not changed.")
            return 0
        choice = service_choice(args.services, services)
        if repos and choice != "user":
            raise RuntimeError("--register-repo needs running services; use --services user.")
        if choice == "user":
            check_user_services(checkout, services)
        with RECEIPT.phase("checkout"):
            acquire_checkout(checkout, args.source, args.revision)
        with _with_installer_lock(checkout):
            install(checkout, corpus, choice,
                    server if args.librarian_executable else None,
                    reader if args.librarian_executable else None,
                    root if args.librarian_executable else None,
                    selection if args.librarian_executable else None,
                    provider, repos, mirrors, guided=args.guided,
                    dev_tools=not args.without_dev_tools,
                    librarian_mcp_name=args.librarian_mcp_name)
        path = RECEIPT.write(checkout, "success", services=choice)
        print(f"\nInstall receipt (elapsed {RECEIPT.document(checkout, 'success')['elapsed_seconds']}s): {path}")
        return 0
    except (OSError, RuntimeError, ValueError, EOFError, subprocess.SubprocessError) as error:
        print(f"ERROR: Installation stopped: {error}", file=sys.stderr)
        if not args.check:
            write_failure_receipt(checkout, str(error))
        print("Completed files/settings are retained. If service registration partially succeeded, "
              "earlier units may still be running; use the printed per-unit stop commands.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

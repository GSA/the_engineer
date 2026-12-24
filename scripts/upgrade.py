#!/usr/bin/env python3
"""Update the Engineer services to the latest kenn-io releases, with rollback.

  status            show pinned and latest versions (read-only)
  run [NAME...]     update services (default: all with a release pin) and Pi
  rollback          restore the binaries, databases and pins saved by the last run

`run` does five things:
  1. asks GitHub for each service's latest release and its SHA-256
  2. downloads the changed archives in parallel and checks each SHA-256
  3. saves the current binaries, databases and pins in .local/upgrade/backup
  4. stops the services, swaps the binaries, moves each submodule to its release
     tag, writes the pins, and starts the services
  5. waits for `local_env.py accept` and every service health check; a failure
     restores step 3 and starts the old services again

A service pinned `null` in scripts/service-releases.json is a source build (a fork
carrying a patch, or a pin past the latest release). `run` leaves it alone; build
it with scripts/build.sh. It moves to releases again once a release contains it.

Nothing is committed or pushed; review `git status` and commit the result.
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_env
import service_binaries

ROOT = local_env.RUNTIME_ROOT
STATE = local_env.STATE
BACKUP = ROOT / ".local/upgrade/backup"
DOWNLOADS = ROOT / ".local/downloads"
SERVICES = local_env.SERVICES
UNITS = local_env.UNITS
# Databases a newer release may migrate; a rollback must put the old schema back.
# Only one backup exists at a time (the last run), so disk use stays bounded.
DATABASES = ("kata/kata.db", "roborev/reviews.db", "roborev/reviews.search.db", "forge/forge.db",
             "agentsview/sessions.db")
PI_PACKAGE = "@earendil-works/pi-coding-agent"
PI_SUBAGENTS_PACKAGE = "pi-subagents"
SEMVER = r"([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?)"
# Every tracked code mention of a pin; read_pins() requires all of them to agree.
PIN_SOURCES = {
    "pi": (
        ("scripts/env_core.py", rf'^PI_VERSION = "{SEMVER}"$'),
        ("dist/install.py", rf'^PI_VERSION = "{SEMVER}"$'),
    ),
    "pi-subagents": (
        ("scripts/env_core.py", rf'"npm:pi-subagents@{SEMVER}"'),
    ),
}
PIN_FILES = sorted({relative for sources in PIN_SOURCES.values() for relative, _ in sources}
                   | {str(service_binaries.PINS_FILE)})


class UpgradeError(RuntimeError):
    pass


def log(message):
    print(f"[upgrade] {message}", flush=True)


def sh(command, *, env=None, capture=False, timeout=None):
    """Run a command, raising UpgradeError on failure. Tests replace this."""
    command = [str(part) for part in command]
    result = subprocess.run(command, check=False, env=env, text=True, timeout=timeout,
                            capture_output=True)
    if result.returncode:
        output = f"{result.stdout}{result.stderr}".strip()
        failed = [line.strip() for line in output.splitlines() if line.startswith("FAIL")]
        detail = "; ".join(failed) or (output.splitlines() or [""])[-1]
        raise UpgradeError(f"{' '.join(command[:4])} exited {result.returncode}: {detail}")
    return result.stdout if capture else ""


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], check=False, text=True, capture_output=True)
    if result.returncode:
        raise UpgradeError(f"git -C {repo} {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


def systemctl(action, unit):
    sh(["systemctl", "--user", action, unit], timeout=120)


# ---------------------------------------------------------------- pins

def read_pins(root=None):
    """Return {pin: version}, failing when any tracked mention disagrees or is missing."""
    root = ROOT if root is None else root
    pins = {}
    for name, sources in PIN_SOURCES.items():
        found = {}
        for relative, pattern in sources:
            matches = re.findall(pattern, (root / relative).read_text(), re.MULTILINE)
            if not matches:
                raise UpgradeError(f"{relative} no longer mentions the {name} pin ({pattern})")
            for version in matches:
                found.setdefault(version, []).append(relative)
        if len(found) != 1:
            raise UpgradeError(f"inconsistent {name} pins: {found}")
        pins[name] = next(iter(found))
    return pins


def write_pin(name, version, root=None):
    root = ROOT if root is None else root
    if not re.fullmatch(SEMVER, version):
        raise UpgradeError(f"{name} version must be semver: {version!r}")
    for relative in sorted({relative for relative, _ in PIN_SOURCES[name]}):
        path = root / relative
        text = path.read_text()
        for source, pattern in PIN_SOURCES[name]:
            if source == relative:
                text = re.sub(pattern, lambda m: m.group(0).replace(m.group(1), version), text,
                              flags=re.MULTILINE)
        path.write_text(text)


def npm_latest(package):
    return sh(["npm", "view", package, "version"], capture=True, timeout=60).strip()


# ---------------------------------------------------------------- plan

def plan(names, pi="latest", pi_subagents="latest"):
    """Return the pins after the update and the services whose binary changes."""
    releases = service_binaries.read_pins(ROOT)
    changed = []
    for name in names:
        if not releases[name]:
            log(f"{name}: source build (null pin); left as is")
            continue
        newest = service_binaries.latest(name)
        if newest != releases[name]:
            log(f"{name}: {releases[name]['version']} -> {newest['version']}")
            releases[name] = newest
            changed.append(name)
    pins = read_pins()
    for name, package, requested in (("pi", PI_PACKAGE, pi), ("pi-subagents", PI_SUBAGENTS_PACKAGE, pi_subagents)):
        if requested != "keep":
            version = npm_latest(package) if requested == "latest" else requested
            if version != pins[name]:
                log(f"{name}: {pins[name]} -> {version}")
                pins[name] = version
    return releases, pins, changed


def release_tag(name, version):
    """Fetch tag v<version> into submodule ``name`` and return its commit."""
    repo = ROOT / name
    tag = f"v{version}"
    git(repo, "fetch", "--quiet", "--no-tags", f"https://github.com/{service_binaries.OWNER}/"
        f"{service_binaries.SERVICES[name]['repo']}.git", f"refs/tags/{tag}:refs/tags/{tag}")
    return git(repo, "rev-parse", f"{tag}^{{commit}}")


# ---------------------------------------------------------------- backup

def binary(name):
    return ROOT / service_binaries.SERVICES[name]["path"]


def backup_database(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source, timeout=60)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def save_backup(names):
    """Save what a rollback needs: old binaries, gitlinks, pin files and databases (services stopped)."""
    shutil.rmtree(BACKUP, ignore_errors=True)
    BACKUP.mkdir(parents=True, mode=0o700)
    manifest = {"binaries": [], "gitlinks": {}, "databases": [], "pin_files": PIN_FILES,
                "pi": read_pins()["pi"]}
    for name in names:
        if binary(name).is_file():
            shutil.copy2(binary(name), BACKUP / name)
            manifest["binaries"].append(name)
        manifest["gitlinks"][name] = git(ROOT / name, "rev-parse", "HEAD")
    for relative in PIN_FILES:
        (BACKUP / "pins" / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, BACKUP / "pins" / relative)
    for relative in DATABASES:
        if (STATE / relative).is_file():
            backup_database(STATE / relative, BACKUP / "db" / relative)
            manifest["databases"].append(relative)
    (BACKUP / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def restore_backup():
    manifest = json.loads((BACKUP / "manifest.json").read_text())
    for name in manifest["binaries"]:
        replace_file(BACKUP / name, binary(name))
    for name, sha in manifest["gitlinks"].items():
        git(ROOT / name, "checkout", "--quiet", "--detach", sha)
    for relative in manifest["pin_files"]:
        replace_file(BACKUP / "pins" / relative, ROOT / relative)
    for relative in manifest["databases"]:
        path = STATE / relative
        for sidecar in (Path(f"{path}-wal"), Path(f"{path}-shm")):
            sidecar.unlink(missing_ok=True)
        replace_file(BACKUP / "db" / relative, path)
    return manifest


def replace_file(source, target):
    temporary = target.with_name(f".{target.name}.upgrade")
    shutil.copy2(source, temporary)
    os.replace(temporary, target)


# ---------------------------------------------------------------- live operations

def local_env_command(*args):
    return [sys.executable, str(ROOT / "scripts/local_env.py"), *args]


def setup_command(config):
    command = local_env_command("setup", *(("--forge-binary", config["forge_binary"])
                                           if config.get("forge_binary") else ("--without-dev-tools",)))
    for key in ("corpus", "librarian_executable", "librarian_reader", "librarian_root",
                "librarian_selection", "librarian_mcp_name"):
        if config.get(key):
            command += [f"--{key.replace('_', '-')}", config[key]]
    return command


def environment_config():
    return json.loads(local_env.private_read(STATE / "environment.json"))


def pi_version(executable):
    return sh([executable, "--version"], env=local_env.base_environment(), capture=True, timeout=30).strip()


def install_pi(version, executable):
    """Install Pi in the same npm prefix as the configured executable."""
    parts = Path(executable).parts
    if "node_modules" not in parts:
        raise UpgradeError(f"cannot locate the npm prefix of {executable}; install Pi {version} by hand")
    index = parts.index("node_modules")
    if parts[index - 1] == "lib":
        prefix, scope = Path(*parts[:index - 1]), ["--global"]
    else:
        prefix, scope = Path(*parts[:index]), []
    npm = prefix / "bin/npm" if (prefix / "bin/npm").is_file() else "npm"
    env = {**os.environ, "PATH": f"{prefix / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"}
    sh([npm, "install", *scope, "--prefix", prefix, "--no-fund", "--no-audit",
        f"{PI_PACKAGE}@{version}"], env=env, timeout=600)


def sync_pi(config):
    """Install the pinned Pi when it differs, refresh setup and the pinned extensions."""
    if pi_version(config["pi_executable"]) != read_pins()["pi"]:
        install_pi(read_pins()["pi"], config["pi_executable"])
    sh(setup_command(config), timeout=300)
    sh(local_env_command("install-pi-extensions"), timeout=600)


def migrate_kata(timeout=180):
    """Start Kata once with migration consent, so a newer schema is applied before the service starts."""
    command = [*local_env.kata_service_command(), "--allow-dev-migration"]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise UpgradeError(f"Kata migration failed: {process.stderr.read().strip()}")
            try:
                local_env.get_json(f"{local_env.KATA_URL}/api/v1/health")
                return
            except OSError:
                time.sleep(1)
        raise UpgradeError(f"Kata did not become healthy within {timeout}s while migrating")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def gate(expected, timeout=180, interval=5):
    """Wait until acceptance passes and each updated service reports its release version."""
    deadline = time.monotonic() + timeout
    while True:
        problems = []
        try:
            sh(local_env_command("accept"), timeout=300)
            status = json.loads(sh(local_env_command("status"), capture=True, timeout=60))
            for name, version in expected.items():
                running = (status.get(f"{name}_service") or {}).get("version", "")
                if running.removeprefix("v") != version:
                    problems.append(f"{name} runs {running or 'nothing'}, expected v{version}")
        except UpgradeError as error:
            problems.append(str(error))
        if not problems:
            return
        if time.monotonic() >= deadline:
            raise UpgradeError("health check failed: " + "; ".join(problems))
        time.sleep(interval)


def stop_services():
    for name in reversed(SERVICES):
        systemctl("stop", UNITS[name])


def start_services():
    for name in SERVICES:
        systemctl("restart", UNITS[name])


# ---------------------------------------------------------------- commands

def status():
    releases = service_binaries.read_pins(ROOT)
    for name in service_binaries.SERVICES:
        pin = releases[name]
        print(f"{name:<14} {pin['version'] if pin else 'source build':<14} "
              f"latest {service_binaries.latest(name)['version']}")
    pins = read_pins()
    print(f"{'pi':<14} {pins['pi']:<14} latest {npm_latest(PI_PACKAGE)}")
    print(f"{'pi-subagents':<14} {pins['pi-subagents']:<14} latest {npm_latest(PI_SUBAGENTS_PACKAGE)}")


def run(names=tuple(service_binaries.SERVICES), pi="latest", pi_subagents="latest", gate_timeout=180):
    if git(ROOT, "status", "--porcelain", "--untracked-files=no", "--", *PIN_FILES, *names):
        raise UpgradeError("pin files or submodules have uncommitted changes; commit or discard them first")
    releases, pins, changed = plan(names, pi, pi_subagents)
    if not changed and pins == read_pins():
        log("everything is already at the latest release")
        return
    # Download and check everything before anything live changes.
    archives = {name: service_binaries.fetch(name, releases[name], DOWNLOADS) for name in changed}
    tags = {name: release_tag(name, releases[name]["version"]) for name in changed}
    config = environment_config()
    stop_services()
    try:
        save_backup(changed)
        for name in changed:
            service_binaries.extract(name, archives[name], binary(name))
            git(ROOT / name, "checkout", "--quiet", "--detach", tags[name])
            git(ROOT, "add", "--", name)
        service_binaries.write_pins(releases, ROOT)
        for name, version in pins.items():
            write_pin(name, version)
        sync_pi(config)
        if "kata" in changed:
            migrate_kata()
        start_services()
        gate({name: releases[name]["version"] for name in changed}, gate_timeout)
    except BaseException as error:
        log(f"update failed, rolling back: {error}")
        rollback(config, gate_timeout)
        raise
    log("updated " + ", ".join(f"{name} v{releases[name]['version']}" for name in changed)
        + f"; Pi {pins['pi']}. Commit the pins: git -C {ROOT} commit -a")


def rollback(config=None, gate_timeout=180):
    if not (BACKUP / "manifest.json").is_file():
        raise UpgradeError(f"no backup in {BACKUP}")
    config = config or environment_config()
    stop_services()
    manifest = restore_backup()
    for name in manifest["gitlinks"]:
        git(ROOT, "add", "--", name)
    sync_pi(config)
    start_services()
    gate({}, gate_timeout)
    log("rolled back; the services run the previous binaries and data")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    run_parser = commands.add_parser("run")
    run_parser.add_argument("names", nargs="*", help="services to update (default: all)")
    run_parser.add_argument("--pi", default="latest", help="Pi version, 'latest' or 'keep'")
    run_parser.add_argument("--pi-subagents", default="latest", help="pi-subagents version, 'latest' or 'keep'")
    for sub in (run_parser, commands.add_parser("rollback")):
        sub.add_argument("--gate-timeout", type=int, default=180)
    args = parser.parse_args(argv)
    unknown = set(getattr(args, "names", ())) - set(service_binaries.SERVICES)
    if unknown:
        parser.error(f"unknown services: {', '.join(sorted(unknown))}")
    try:
        if args.command == "status":
            status()
        elif args.command == "run":
            run(tuple(args.names) or tuple(service_binaries.SERVICES), args.pi, args.pi_subagents,
                args.gate_timeout)
        else:
            rollback(gate_timeout=args.gate_timeout)
    except (UpgradeError, service_binaries.ReleaseError, OSError) as error:
        print(f"upgrade: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

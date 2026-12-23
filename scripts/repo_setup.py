"""`init-repo`: bind the repo_init step runner to the real Forge, roborev and Kata."""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import urllib.error

import accept
import env_core
import handoff
import repo_init
import services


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
    def forge_up():
        try:
            if services.forge_probe() is None:
                raise repo_init.ServiceUnavailable(
                    f"Forge is not answering on {env_core.loopback_address(env_core.FORGE_PORT)}")
        except urllib.error.URLError as error:
            raise repo_init.ServiceUnavailable(f"Forge is unreachable: {error}") from error

    def register(repo):
        env_core.settings()
        forge_up()
        try:
            if any(Path(project["local_path"]).resolve() == repo for project in services.api("GET", "/projects")["projects"]):
                return "SKIP", "already registered with Forge"
            with contextlib.redirect_stdout(io.StringIO()):
                services.register_project(repo)
        except urllib.error.URLError as error:
            raise repo_init.ServiceUnavailable(f"Forge is unreachable: {error}") from error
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
                raise repo_init.ServiceUnavailable("Kata daemon is not reachable") from error
            raise

    def kata_mapping(project):
        forge_up()
        try:
            listing = handoff.handoff_get("forge", "/kata/project-mappings")
        except urllib.error.URLError as error:
            raise repo_init.ServiceUnavailable(f"Forge could not read Kata project mappings: {error}") from error
        item = next((item for item in listing["projects"] if item["project_name"] == project), None)
        if item is None:
            return "", ""
        return item["status"], ((item.get("repo") or {}).get("repo_path") or "").lower()

    return repo_init.InitServices(
        command=f"{sys.executable} {env_core.RUNTIME_ROOT / 'scripts/local_env.py'}",
        register=register, roborev_init=roborev_init, kata_init=kata_init,
        kata_mapping=kata_mapping, verify=accept.accept_repo)


def init_repo(path, *, project=None, skip_kata=False, remove_guard=False):
    return repo_init.init_repo(path, init_repo_services(), project=project,
                               skip_kata=skip_kata, remove_guard_only=remove_guard)

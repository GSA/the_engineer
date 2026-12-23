"""Test helper: one fixture for a private STATE and HOME under the checkout's ignored .local/."""

import contextlib
import io
import os
from pathlib import Path
import pwd
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import env_core
import local_env
import local_state
import services


def private_environment(case, *, prefix="engineer-test-", state="environment", home="home", homes=()):
    """Point `local_env.STATE` and every home lookup at a scratch tree removed after `case`.

    Patches STATE, the HOME variable (so `Path.home()` follows) and `pwd.getpwuid`.
    Each object in `homes` also gets its `HOME` attribute set. Returns `root`, `state` and
    `home`; only `home` is created. Patches stop through `case.addCleanup`.
    """
    temporary = tempfile.TemporaryDirectory(prefix=prefix, dir=local_state.state_parent())
    case.addCleanup(temporary.cleanup)
    root = Path(temporary.name)
    paths = SimpleNamespace(root=root, state=root / state, home=root / home)
    paths.home.mkdir(parents=True)
    patches = [
        patch.object(env_core, "STATE", paths.state),
        patch.dict(os.environ, {"HOME": str(paths.home)}),
        patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(paths.home))),
        *(patch.object(owner, "HOME", paths.home) for owner in homes),
    ]
    for item in patches:
        item.start()
        case.addCleanup(item.stop)
    return paths


class IsolatedStateCase(unittest.TestCase):
    """A private STATE, HOME and global Pi directory; `state` itself is not created."""

    def setUp(self):
        private = private_environment(self, prefix="local-env-test-", home="real-home")
        cwd = Path.cwd()
        self.addCleanup(os.chdir, cwd)
        self.root, self.state, self.home = private.root, private.state, private.home
        self.addCleanup(patch.stopall)
        self.global_pi = self.root / "global-pi"
        self.global_pi.mkdir()
        patch.object(env_core, "GLOBAL_PI", self.global_pi).start()

    def key(self):
        local_env.private_write(self.state / "secrets/usai-api-key", "test-only-token\n", replace=True)

    def save_catalog(self, limits):
        local_env.save_usai_catalog("https://usai.example.test/v1", sorted(limits), limits)

    def provider(self):
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_provider("https://usai.example.test/v1", "demo-model", "openai-completions")


class PrivateStateCase(IsolatedStateCase):
    """Isolated state holding only `environment.json`, `secrets` and `pi`, with no `setup` output.

    For tests that read or write a few files under `state`; use `LocalEnvironmentCase` when a
    test needs the generated configs, extension copy, or any installation, migration, permission
    or launch behavior of `setup`.
    """

    def setUp(self):
        super().setUp()
        for name in ("", "secrets", "pi"):
            env_core.private_dir(self.state / name)
        config = {"unit_prefix": "engineer"}
        if env_core.PORT_OFFSET:
            config["port_offset"] = env_core.PORT_OFFSET
        env_core.json_write(self.state / "environment.json", config)


class LocalEnvironmentCase(IsolatedStateCase):
    """A configured private environment: `setup` has run against a synthetic corpus and Forge binary."""

    def setUp(self):
        super().setUp()
        self.corpus = self.root / "corpus"
        server = self.corpus / "tools/context-mcp/.venv/bin/qualified-context-mcp"
        server.parent.mkdir(parents=True)
        server.write_text("#!/bin/sh\nexit 0\n")
        server.chmod(0o755)
        reader = self.corpus / "tools/context-index/context_index.py"
        reader.parent.mkdir(parents=True)
        reader.touch()
        self.binary = self.root / "forge"
        self.binary.touch()
        self.binary.chmod(0o755)
        patch.object(shutil, "which", return_value="/usr/bin/pi").start()
        patch.object(env_core, "verify_pi", return_value="/usr/bin/pi").start()
        # Forge may be explicitly running on the developer host; tests model the
        # normal stopped state unless a test opts into a probe response.
        patch.object(services, "forge_probe", return_value=None).start()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)

#!/usr/bin/env python3
"""upgrade.py: pins stay consistent, a good update swaps binaries, a bad one restores everything."""

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import service_binaries
import upgrade

GIT_ENV = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


class TrackedPinTests(unittest.TestCase):
    def test_every_tracked_pin_mention_agrees(self):
        pins = upgrade.read_pins(Path(__file__).resolve().parent.parent)
        self.assertEqual(set(pins), {"pi", "pi-subagents"})


class PinTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        sources = {"pi": (("a.py", rf'^PI_VERSION = "{upgrade.SEMVER}"$'),
                          ("b.md", rf"pi-coding-agent@{upgrade.SEMVER}"))}
        (self.root / "a.py").write_text('PI_VERSION = "1.4.0"\n')
        (self.root / "b.md").write_text("npm i pi-coding-agent@1.4.0\n")
        patcher = patch.object(upgrade, "PIN_SOURCES", sources)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_write_pin_updates_every_mention(self):
        upgrade.write_pin("pi", "1.5.0", self.root)
        self.assertEqual(upgrade.read_pins(self.root), {"pi": "1.5.0"})

    def test_partial_bump_is_reported(self):
        (self.root / "b.md").write_text("pi-coding-agent@1.5.0\n")
        with self.assertRaisesRegex(upgrade.UpgradeError, "inconsistent pi pins"):
            upgrade.read_pins(self.root)

    def test_non_semver_version_is_rejected(self):
        with self.assertRaisesRegex(upgrade.UpgradeError, "semver"):
            upgrade.write_pin("pi", "latest; rm -rf", self.root)


class RunTests(unittest.TestCase):
    """A fake checkout with a kata submodule, its binary, a database and the pin files."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        root = self.root = Path(temp.name).resolve()
        upstream = root / "kata-upstream"
        upstream.mkdir()
        git(upstream, "init", "--quiet", "--initial-branch=main")
        (upstream / "f").write_text("old\n")
        git(upstream, "add", "f")
        git(upstream, "commit", "--quiet", "-m", "old")
        self.old_sha = git(upstream, "rev-parse", "HEAD")
        (upstream / "f").write_text("new\n")
        git(upstream, "commit", "--quiet", "-am", "new")
        git(upstream, "tag", "v1.1.0")
        self.new_sha = git(upstream, "rev-parse", "HEAD")
        checkout = root / "checkout"
        subprocess.run(["git", "clone", "--quiet", str(upstream), str(checkout / "kata")], check=True)
        git(checkout / "kata", "checkout", "--quiet", "--detach", self.old_sha)
        (checkout / "scripts").mkdir()
        self.releases = {"kata": {"version": "1.0.0", "sha256": "a" * 64}, "roborev": None,
                         "agentsview": None, "forge": None}
        (checkout / "scripts/service-releases.json").write_text(json.dumps(self.releases))
        (checkout / "pins.txt").write_text('PI = "1.4.0"\n')
        (checkout / ".gitignore").write_text(".local/\n")
        git(checkout, "init", "--quiet")
        git(checkout, "-c", "advice.addEmbeddedRepo=false", "add", ".")
        git(checkout, "commit", "--quiet", "-m", "pin")
        self.checkout = checkout
        self.binary = checkout / "kata/kata"
        self.binary.write_text("old binary\n")
        state = checkout / ".local/environment"
        (state / "kata").mkdir(parents=True)
        self.db = state / "kata/kata.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("create table issues (title text)")
        self.calls = []
        self.healthy = True

        def extract(name, archive, destination):
            destination.write_text("new binary\n")
            return destination

        def gate(expected, timeout=180):
            self.calls.append(("gate", dict(expected)))
            if expected and not self.healthy:
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("create table migrated (x)")
                raise upgrade.UpgradeError("health check failed")

        for target, name, value in (
            (upgrade, "ROOT", checkout), (upgrade, "STATE", state),
            (upgrade, "BACKUP", checkout / ".local/upgrade/backup"),
            (upgrade, "DATABASES", ("kata/kata.db",)),
            (upgrade, "PIN_SOURCES", {"pi": (("pins.txt", rf'PI = "{upgrade.SEMVER}"'),),
                                      "pi-subagents": (("pins.txt", rf'PI = "{upgrade.SEMVER}"'),)}),
            (upgrade, "PIN_FILES", ["pins.txt", "scripts/service-releases.json"]),
            (upgrade, "npm_latest", lambda package: "1.4.0"),
            (upgrade, "environment_config", lambda: {}),
            (upgrade, "sync_pi", lambda config: self.calls.append(("sync_pi",))),
            (upgrade, "migrate_kata", lambda: self.calls.append(("migrate_kata",))),
            (upgrade, "systemctl", lambda action, unit: self.calls.append((action, unit))),
            (upgrade, "gate", gate),
            (upgrade, "release_tag", lambda name, version: git(checkout / name, "rev-parse", f"v{version}")),
            (service_binaries, "latest", lambda name: {"version": "1.1.0", "sha256": "b" * 64}),
            (service_binaries, "fetch", lambda name, pin, cache: cache / "archive"),
            (service_binaries, "extract", extract),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_update(self):
        with contextlib.redirect_stdout(io.StringIO()):
            upgrade.run(("kata",))

    def tables(self):
        with closing(sqlite3.connect(self.db)) as db:
            return {row[0] for row in db.execute("select name from sqlite_master")}

    def test_update_swaps_the_binary_moves_the_gitlink_and_pins_the_release(self):
        self.run_update()
        self.assertEqual(self.binary.read_text(), "new binary\n")
        self.assertEqual(git(self.checkout / "kata", "rev-parse", "HEAD"), self.new_sha)
        self.assertEqual(git(self.checkout, "diff", "--cached", "--name-only"), "kata")
        self.assertEqual(service_binaries.read_pins(self.checkout)["kata"]["version"], "1.1.0")
        self.assertIn(("migrate_kata",), self.calls)
        self.assertEqual(self.calls[-1], ("gate", {"kata": "1.1.0"}))

    def test_failed_health_check_restores_binary_gitlink_pins_and_data(self):
        self.healthy = False
        with self.assertRaisesRegex(upgrade.UpgradeError, "health check failed"), \
                contextlib.redirect_stdout(io.StringIO()):
            upgrade.run(("kata",))
        self.assertEqual(self.binary.read_text(), "old binary\n")
        self.assertEqual(git(self.checkout / "kata", "rev-parse", "HEAD"), self.old_sha)
        self.assertEqual(git(self.checkout, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual(self.tables(), {"issues"})
        self.assertEqual(self.calls[-1], ("gate", {}))

    def test_nothing_to_do_touches_no_service(self):
        self.releases["kata"] = {"version": "1.1.0", "sha256": "b" * 64}
        (self.checkout / "scripts/service-releases.json").write_text(json.dumps(self.releases))
        git(self.checkout, "commit", "--quiet", "-am", "current")
        self.run_update()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.binary.read_text(), "old binary\n")


class InstallPiTests(unittest.TestCase):
    def test_global_and_local_npm_prefixes(self):
        for executable, expected in (
            ("/n/v26/lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js",
             ["install", "--global", "--prefix", "/n/v26"]),
            ("/h/.local/engi-pi/node_modules/@earendil-works/pi-coding-agent/dist/cli.js",
             ["install", "--prefix", "/h/.local/engi-pi"]),
        ):
            with self.subTest(executable=executable), patch.object(upgrade, "sh") as sh:
                upgrade.install_pi("1.5.0", executable)
                command = [str(part) for part in sh.call_args.args[0]]
                self.assertEqual(command[1:1 + len(expected)], expected)
                self.assertEqual(command[-1], "@earendil-works/pi-coding-agent@1.5.0")

    def test_unknown_layout_is_refused(self):
        with self.assertRaisesRegex(upgrade.UpgradeError, "npm prefix"):
            upgrade.install_pi("1.5.0", "/usr/bin/pi")


if __name__ == "__main__":
    unittest.main()

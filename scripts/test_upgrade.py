#!/usr/bin/env python3
"""Tests for upgrade.py: pins, submodule advancement, snapshots, rollback and the pipeline."""

import contextlib
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import upgrade

GIT_ENV = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


def commit(repo, name, text, message):
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class TempRoot(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        env = patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.temp.cleanup)

    def upstream_and_clone(self, name="kata"):
        upstream = self.root / f"{name}-upstream"
        upstream.mkdir()
        git(upstream, "init", "--quiet", "--initial-branch=main")
        commit(upstream, "base.txt", "base\n", "base")
        clone = self.root / "checkout" / name
        clone.parent.mkdir(exist_ok=True)
        subprocess.run(["git", "clone", "--quiet", str(upstream), str(clone)], check=True)
        return upstream, clone


class TrackedPinTests(unittest.TestCase):
    def test_every_tracked_pin_mention_agrees(self):
        # Check the tracked files of this source tree, which is a linked worktree in Forge.
        pins = upgrade.read_pins(Path(__file__).resolve().parent.parent)
        self.assertEqual(set(pins), {"pi", "pi-subagents"})


class PinTests(TempRoot):
    def setUp(self):
        super().setUp()
        self.sources = {"pi": (("a.py", rf'^PI_VERSION = "{upgrade.SEMVER}"$'),
                               ("b.md", rf"pi-coding-agent@{upgrade.SEMVER}")),
                        "pi-subagents": (("a.py", rf'"npm:pi-subagents@{upgrade.SEMVER}"'),)}
        (self.root / "a.py").write_text('PI_VERSION = "1.4.0"\nX = "npm:pi-subagents@0.83.0"\n')
        (self.root / "b.md").write_text("npm i pi-coding-agent@1.4.0; again pi-coding-agent@1.4.0\n")
        patcher = patch.object(upgrade, "PIN_SOURCES", self.sources)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_write_pin_updates_every_mention_and_nothing_else(self):
        upgrade.write_pin("pi", "1.5.0", self.root)
        self.assertEqual(upgrade.read_pins(self.root), {"pi": "1.5.0", "pi-subagents": "0.83.0"})
        self.assertEqual((self.root / "b.md").read_text(),
                         "npm i pi-coding-agent@1.5.0; again pi-coding-agent@1.5.0\n")

    def test_partial_bump_is_reported(self):
        (self.root / "b.md").write_text("pi-coding-agent@1.5.0\n")
        with self.assertRaisesRegex(upgrade.UpgradeError, "inconsistent pi pins"):
            upgrade.read_pins(self.root)

    def test_missing_mention_is_reported(self):
        (self.root / "b.md").write_text("no pin here\n")
        with self.assertRaisesRegex(upgrade.UpgradeError, "no longer mentions"):
            upgrade.read_pins(self.root)

    def test_non_semver_version_is_rejected(self):
        with self.assertRaisesRegex(upgrade.UpgradeError, "semver"):
            upgrade.write_pin("pi", "latest; rm -rf", self.root)


class SubmoduleTests(TempRoot):
    def test_fast_forwards_without_carried_commits(self):
        upstream, clone = self.upstream_and_clone()
        new = commit(upstream, "new.txt", "new\n", "upstream change")
        result = upgrade.advance_submodule(clone)
        self.assertEqual(result["to"], new)
        self.assertEqual(result["carried"], [])
        self.assertTrue(result["published"])

    def test_replays_carried_commit_onto_upstream(self):
        upstream, clone = self.upstream_and_clone()
        carried = commit(clone, "local.txt", "patch\n", "carried patch")
        new = commit(upstream, "new.txt", "new\n", "upstream change")
        result = upgrade.advance_submodule(clone)
        self.assertEqual(result["carried"], [carried])
        self.assertEqual(git(clone, "rev-parse", "HEAD~1"), new)
        self.assertEqual((clone / "local.txt").read_text(), "patch\n")
        self.assertFalse(result["published"])

    def test_drops_carried_commit_that_upstream_merged(self):
        upstream, clone = self.upstream_and_clone()
        commit(clone, "local.txt", "patch\n", "carried patch")
        new = commit(upstream, "local.txt", "patch\n", "upstream took the patch")
        result = upgrade.advance_submodule(clone)
        self.assertEqual(result["to"], new)
        self.assertEqual(result["carried"], [])

    def test_conflicting_carried_commit_restores_original(self):
        upstream, clone = self.upstream_and_clone()
        original = commit(clone, "base.txt", "local\n", "carried edit")
        commit(upstream, "base.txt", "upstream\n", "conflicting edit")
        with self.assertRaisesRegex(upgrade.UpgradeError, "conflicts"):
            upgrade.advance_submodule(clone)
        self.assertEqual(git(clone, "rev-parse", "HEAD"), original)
        self.assertEqual(git(clone, "status", "--porcelain"), "")

    def test_release_advance_moves_to_the_tag_only_when_it_contains_head(self):
        upstream, clone = self.upstream_and_clone()
        released = commit(upstream, "new.txt", "new\n", "released change")
        git(upstream, "tag", "v1.1.0")
        result = upgrade.advance_to_release(clone, "1.1.0")
        self.assertEqual((result["to"], git(clone, "rev-parse", "HEAD")), (released, released))
        # A pin past the release (or a fork patch) stays put and keeps building from source.
        ahead = commit(clone, "local.txt", "patch\n", "fork patch")
        self.assertIsNone(upgrade.advance_to_release(clone, "1.1.0"))
        self.assertEqual(git(clone, "rev-parse", "HEAD"), ahead)

    def test_dirty_submodule_is_refused(self):
        _, clone = self.upstream_and_clone()
        (clone / "base.txt").write_text("edited\n")
        with self.assertRaisesRegex(upgrade.UpgradeError, "uncommitted"):
            upgrade.advance_submodule(clone)


class SetupCommandTests(unittest.TestCase):
    def test_teammate_config_without_corpus_omits_the_flag(self):
        command = upgrade.setup_command({"forge_binary": "/fake/forge"})
        self.assertNotIn("--corpus", command)
        self.assertEqual(command[-2:], ["--forge-binary", "/fake/forge"])

    def test_config_without_dev_tools_stays_without_them(self):
        command = upgrade.setup_command({"pi_executable": "/fake/pi"})
        self.assertNotIn("--forge-binary", command)
        self.assertEqual(command[-1], "--without-dev-tools")

    def test_setup_command_forwards_librarian_mcp_name(self):
        command = upgrade.setup_command({"forge_binary": "/fake/forge", "librarian_mcp_name": "team-librarian"})
        self.assertEqual(command[-4:], ["--forge-binary", "/fake/forge", "--librarian-mcp-name", "team-librarian"])


class LiveRollbackTests(TempRoot):
    """A fake live environment: a superproject pinning kata, services, data and a binary."""

    def setUp(self):
        super().setUp()
        self.upstream, self.repo = self.upstream_and_clone("kata")
        checkout = self.repo.parent
        self.state = checkout / ".local/environment"
        (self.state / "kata").mkdir(parents=True, mode=0o700)
        self.state.chmod(0o700)
        env_path = self.state / "environment.json"
        env_path.write_text(json.dumps({"pi_executable": "/fake/pi", "corpus": "/fake/corpus",
                                        "forge_binary":
                                        str(checkout / "forge/kenn-forge")}))
        env_path.chmod(0o600)
        self.config = self.state / "kata/config.toml"
        self.config.write_text("listen = 'old'\n")
        self.db = self.state / "kata/kata.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("create table issues (title text)")
            db.execute("insert into issues values ('before')")
        self.binary = self.repo / "kata"
        self.binary.write_text("old binary\n")
        (checkout / "pins.txt").write_text('PI = "1.4.0"\nnpm i pi@1.4.0\n')
        (checkout / "scripts").mkdir()
        (checkout / "scripts/service-releases.json").write_text("{}\n")
        # The checkout is a superproject whose committed gitlink pins kata.
        (checkout / ".gitignore").write_text(".local/\n")
        git(checkout, "init", "--quiet")
        git(checkout, "-c", "advice.addEmbeddedRepo=false", "add", ".gitignore", "pins.txt",
            "scripts/service-releases.json", "kata")
        git(checkout, "commit", "--quiet", "-m", "pin")
        self.checkout = checkout
        self.original = git(self.repo, "rev-parse", "HEAD")
        self.calls = []
        self.pi = {"version": "1.4.0"}
        for name, value in {
            "ROOT": checkout, "STATE": self.state, "UPGRADE_DIR": checkout / ".local/upgrade",
            "SUBMODULES": ("kata",), "RELEASED": (), "DATABASES": ("kata/kata.db",), "CONFIGS": ("kata/config.toml",),
            "PIN_SOURCES": {"pi": (("pins.txt", rf'PI = "{upgrade.SEMVER}"'),
                                   ("pins.txt", rf"pi@{upgrade.SEMVER}"))},
            "shipped": lambda config: [self.binary],
            "npm_latest": lambda package: "1.5.0",
            "pi_version": lambda executable: self.pi["version"],
            "systemctl": lambda action, unit: self.calls.append((action, unit)),
            "install_pi": lambda version, executable: self.calls.append(("install_pi", version))
            or self.pi.update(version=version),
            # Every live command is `python local_env.py <subcommand> ...`.
            "sh": lambda command, **kw: self.calls.append(("sh", command[2])) or "",
            "gate": lambda timeout=180: self.calls.append(("gate",)),
            "migrate_kata": lambda: self.calls.append(("migrate_kata",)),
        }.items():
            patcher = patch.object(upgrade, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def staged(self, root=None):
        return git(root or self.checkout, "diff", "--cached", "--name-only")

    def quiet(self, function, *args, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return function(*args, **kwargs)

    def snapshot(self):
        return self.quiet(upgrade.snapshot, "test")

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            tables = {row[0] for row in db.execute("select name from sqlite_master")}
            return tables, [row[0] for row in db.execute("select title from issues")]

    def assert_live_untouched(self):
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.original)
        self.assertEqual(self.staged(), "")
        self.assertEqual(upgrade.read_pins(), {"pi": "1.4.0"})
        self.assertEqual(self.binary.read_text(), "old binary\n")

    def apply_and_verify(self, check=None):
        """Apply an upstream change and a Pi bump to the tree, then build and verify it."""
        change = len(git(self.upstream, "rev-list", "HEAD").split())
        self.new = commit(self.upstream, f"new{change}.txt", "new\n", "upstream change")
        self.quiet(upgrade.apply, ("kata",), "latest", "keep")
        build = lambda: (upgrade.tree() / "kata/kata").write_text("new binary\n")
        with patch.object(upgrade, "install_candidate_binaries", build), \
                patch.object(upgrade, "check_candidate", check or MagicMock()):
            self.quiet(upgrade.verify, smoke=False)

    def failing_cutover(self, manifest):
        def gate(timeout=180):
            self.calls.append(("gate",))
            if self.calls.count(("gate",)) == 1:
                self.assertEqual(self.binary.read_text(), "new binary\n")
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("create table migrated (x)")
                raise upgrade.UpgradeError("gate failed: accept exited 1")

        with patch.object(upgrade, "gate", gate), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(upgrade.UpgradeError, "gate failed"):
            upgrade.cutover(manifest)

    def test_apply_and_verify_change_only_the_candidate_tree(self):
        self.apply_and_verify()
        self.assert_live_untouched()
        tree = upgrade.tree()
        self.assertEqual(git(tree / "kata", "rev-parse", "HEAD"), self.new)
        self.assertEqual(self.staged(tree), "kata")
        self.assertEqual(upgrade.read_pins(tree), {"pi": "1.5.0"})
        self.assertEqual(upgrade.load_candidate()["pins"], {"pi": "1.5.0"})
        self.assertEqual(self.calls, [])

    def test_failed_verify_withdraws_the_previous_verification(self):
        self.apply_and_verify()
        failing = MagicMock(side_effect=upgrade.UpgradeError("tests"))
        with patch.object(upgrade, "install_candidate_binaries"), patch.object(upgrade, "check_candidate", failing), \
                self.assertRaisesRegex(upgrade.UpgradeError, "tests"):
            self.quiet(upgrade.verify, smoke=False)
        with self.assertRaisesRegex(upgrade.UpgradeError, "no verified candidate"):
            upgrade.load_candidate()

    def test_cutover_refuses_a_candidate_changed_after_verify(self):
        manifest = self.snapshot()
        for change in (lambda: upgrade.write_pin("pi", "1.6.0", upgrade.tree()),
                       lambda: commit(upgrade.tree() / "kata", "later.txt", "later\n", "later")):
            with self.subTest():
                self.apply_and_verify()
                change()
                with self.assertRaisesRegex(upgrade.UpgradeError, "verify` again"):
                    self.quiet(upgrade.cutover, manifest)
                self.assertEqual(self.calls, [])
                self.assert_live_untouched()

    def test_cutover_moves_the_live_checkout_to_the_candidate(self):
        manifest = self.snapshot()
        self.apply_and_verify()
        self.quiet(upgrade.cutover, manifest)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.new)
        self.assertEqual(self.staged(), "kata")
        self.assertEqual(upgrade.read_pins(), {"pi": "1.5.0"})
        self.assertEqual(self.binary.read_text(), "new binary\n")
        self.assertFalse(upgrade.tree().exists())
        self.assertFalse(upgrade.candidate_marker().exists())
        units = [upgrade.UNITS[name] for name in upgrade.SERVICES]
        self.assertEqual(self.calls, [
            *(("stop", unit) for unit in reversed(units)), ("install_pi", "1.5.0"),
            ("sh", "setup"), ("sh", "install-pi-extensions"), ("migrate_kata",),
            *(("restart", unit) for unit in units), ("gate",),
        ])

    def test_failed_cutover_rolls_back_to_data_captured_at_cutover(self):
        manifest = self.snapshot()
        # The live services keep writing while the candidate builds and verifies.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("insert into issues values ('during verify')")
        self.config.write_text("listen = 'during'\n")
        self.apply_and_verify()
        self.failing_cutover(manifest)
        self.assert_live_untouched()
        self.assertEqual(self.rows(), ({"issues"}, ["before", "during verify"]))
        self.assertEqual(self.config.read_text(), "listen = 'during'\n")
        self.assertIn("state_captured_at", upgrade.load_snapshot(manifest["id"]))
        kept = next((upgrade.UPGRADE_DIR / "snapshots" / manifest["id"]).glob("pre-rollback-*"))
        with closing(sqlite3.connect(kept / self.db.relative_to("/"))) as db, db:
            self.assertIn("migrated", {r[0] for r in db.execute("select name from sqlite_master")})
        units = [upgrade.UNITS[name] for name in upgrade.SERVICES]
        stops = [("stop", unit) for unit in reversed(units)]
        self.assertEqual(self.calls, [
            *stops, ("install_pi", "1.5.0"), ("sh", "setup"), ("sh", "install-pi-extensions"), ("migrate_kata",),
            *(("restart", unit) for unit in units), ("gate",),
            *stops, ("install_pi", "1.4.0"), ("sh", "install-pi-extensions"),
            *(("start", unit) for unit in units), ("gate",),
        ])

    def test_rollback_repairs_partially_written_pins(self):
        manifest = self.snapshot()
        (self.checkout / "pins.txt").write_text('PI = "1.5.0"\nnpm i pi@1.4.0\n')
        self.quiet(upgrade.rollback, manifest)
        self.assertEqual((self.checkout / "pins.txt").read_text(), 'PI = "1.4.0"\nnpm i pi@1.4.0\n')

    def test_drill_stops_services_before_snapshotting(self):
        self.quiet(upgrade.drill)
        units = [upgrade.UNITS[name] for name in upgrade.SERVICES]
        stops = [("stop", unit) for unit in reversed(units)]
        self.assertEqual(self.calls[:len(stops) * 2], stops * 2)
        self.assertEqual(self.calls[-1], ("gate",))
        self.assertEqual(self.rows(), ({"issues"}, ["before"]))
        self.assertEqual(self.staged(), "")

    def test_drill_restarts_services_when_the_snapshot_fails(self):
        with patch.object(upgrade, "snapshot", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            upgrade.drill()
        units = [upgrade.UNITS[name] for name in upgrade.SERVICES]
        self.assertEqual(self.calls, [*(("stop", u) for u in reversed(units)),
                                      *(("start", u) for u in units)])

    def test_snapshots_are_pruned_and_latest_is_default(self):
        ids = [self.snapshot()["id"] for _ in range(upgrade.KEEP_SNAPSHOTS + 2)]
        self.assertEqual([m["id"] for m in upgrade.snapshots()], ids[-upgrade.KEEP_SNAPSHOTS:])
        self.assertEqual(upgrade.load_snapshot()["id"], ids[-1])
        with self.assertRaisesRegex(upgrade.UpgradeError, "unknown snapshot"):
            upgrade.load_snapshot("missing")


class PipelineTests(unittest.TestCase):
    def run_pipeline(self, failing=None):
        steps = MagicMock()
        steps.snapshot.return_value = {"id": "snap"}
        if failing:
            getattr(steps, failing).side_effect = upgrade.UpgradeError(f"{failing} broke")
        with patch.multiple(upgrade, snapshot=steps.snapshot, apply=steps.apply, verify=steps.verify,
                            cutover=steps.cutover, rollback=steps.rollback), \
                contextlib.redirect_stdout(io.StringIO()):
            if failing:
                with self.assertRaisesRegex(upgrade.UpgradeError, f"{failing} broke"):
                    upgrade.run()
            else:
                upgrade.run()
        return steps

    def test_success_cuts_over_without_rolling_back(self):
        steps = self.run_pipeline()
        steps.cutover.assert_called_once_with({"id": "snap"}, 180)
        self.assertFalse(steps.rollback.called)

    def test_failure_before_cutover_touches_nothing_live(self):
        for step in ("apply", "verify"):
            with self.subTest(step=step):
                steps = self.run_pipeline(step)
                self.assertFalse(steps.rollback.called)
                self.assertFalse(steps.cutover.called)

    def test_cutover_owns_live_rollback(self):
        steps = self.run_pipeline("cutover")
        steps.cutover.assert_called_once_with({"id": "snap"}, 180)
        self.assertFalse(steps.rollback.called)


class GateTests(unittest.TestCase):
    def test_gate_names_the_failing_acceptance_checks(self):
        def sh(command, **kw):
            raise upgrade.UpgradeError("accept exited 1", output="PASS pi\nFAIL submodules: drift\n")
        with patch.object(upgrade, "sh", side_effect=sh), \
                self.assertRaisesRegex(upgrade.UpgradeError, "FAIL submodules: drift"):
            upgrade.gate(timeout=0)

    def test_gate_rejects_a_service_running_another_revision(self):
        status = {f"{name}_service": {"version": "v1.0.0-1-gaaaaaaa"} for name in upgrade.SERVICES}
        with patch.object(upgrade, "sh", side_effect=lambda command, **kw:
                          json.dumps(status) if command[-1] == "status" else ""), \
                patch.object(upgrade, "git", return_value="bbbbbbbbbb"), \
                self.assertRaisesRegex(upgrade.UpgradeError, "expected bbbbbbbbb"):
            upgrade.gate(timeout=0)

    def test_gate_accepts_exact_release_tags_and_enforces_revision_when_present(self):
        head = "0af191d6ebfa6c1102bb8005fa90c442bace4270"
        git_out = lambda _repo, *args: head if args[:2] == ("rev-parse", "HEAD") else "v0.11.0"
        status = {
            "kata_service": {"version": "v0.26.0-2-g0af191d6"},
            "roborev_service": {"version": "v0.11.0"},
            "agentsview_service": {"version": "v0.11.0"},
            "forge_service": {"version": "v0.11.0", "revision": head},
        }
        with patch.object(upgrade, "sh", side_effect=lambda command, **kw:
                          json.dumps(status) if command[-1] == "status" else ""), \
                patch.object(upgrade, "git", side_effect=git_out), \
                contextlib.redirect_stdout(io.StringIO()):
            upgrade.gate(timeout=0)

        stale_revision = {**status, "forge_service": {"version": "v0.11.0", "revision": "deadbeef00"}}
        with patch.object(upgrade, "sh", side_effect=lambda command, **kw:
                          json.dumps(stale_revision) if command[-1] == "status" else ""), \
                patch.object(upgrade, "git", side_effect=git_out), \
                self.assertRaisesRegex(upgrade.UpgradeError, "forge runs v0.11.0, expected 0af191d6e"):
            upgrade.gate(timeout=0)

        off_tag = {**status, "roborev_service": {"version": "v0.11.0-50-gfff8f859"}}
        with patch.object(upgrade, "sh", side_effect=lambda command, **kw:
                          json.dumps(off_tag) if command[-1] == "status" else ""), \
                patch.object(upgrade, "git", side_effect=git_out), \
                self.assertRaisesRegex(upgrade.UpgradeError, "roborev runs v0.11.0-50-gfff8f859"):
            upgrade.gate(timeout=0)

    def test_gate_reports_failed_acceptance(self):
        def sh(command, **kw):
            raise upgrade.UpgradeError("accept exited 1")
        with patch.object(upgrade, "sh", side_effect=sh), \
                self.assertRaisesRegex(upgrade.UpgradeError, "accept exited 1"):
            upgrade.gate(timeout=0)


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

    def test_candidate_pi_is_isolated_and_version_checked(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(upgrade, "UPGRADE_DIR", Path(tmp)), \
                patch.object(upgrade, "sh") as sh, \
                patch.object(upgrade, "pi_version", return_value="1.5.0"):
            bin_dir = upgrade.candidate_pi("1.5.0")
            self.assertEqual(bin_dir, Path(tmp) / "tree/.local/pi-1.5.0/node_modules/.bin")
            command = [str(part) for part in sh.call_args.args[0]]
            self.assertNotIn("--global", command)
            self.assertEqual(command[-1], "@earendil-works/pi-coding-agent@1.5.0")
            bin_dir.mkdir(parents=True)
            (bin_dir / "pi").touch()
            sh.reset_mock()
            upgrade.candidate_pi("1.5.0")
            sh.assert_not_called()
            with self.assertRaisesRegex(upgrade.UpgradeError, "not 1.6.0"):
                upgrade.candidate_pi("1.6.0")

    def test_unknown_layout_is_refused(self):
        with self.assertRaisesRegex(upgrade.UpgradeError, "npm prefix"):
            upgrade.install_pi("1.5.0", "/usr/bin/pi")


if __name__ == "__main__":
    unittest.main()

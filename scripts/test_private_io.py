#!/usr/bin/env python3
"""Tests for private_io.py and script_loader.py (synthetic data only)."""

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import local_env
import private_io
import script_loader


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


class PrivateIoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old_umask = os.umask(0o000)  # a permissive umask must not widen the mode
        self.addCleanup(os.umask, self.old_umask)

    def test_write_exclusive_creates_0600_and_never_overwrites(self):
        path = self.root / "new.txt"
        private_io.write_exclusive(path, "synthetic\n")
        self.assertEqual(path.read_text(), "synthetic\n")
        self.assertEqual(mode(path), 0o600)
        with self.assertRaises(FileExistsError):
            private_io.write_exclusive(path, "other")
        self.assertEqual(path.read_text(), "synthetic\n")

    def test_write_exclusive_accepts_bytes_and_refuses_a_symlink(self):
        private_io.write_exclusive(self.root / "b.bin", b"\x00\x01")
        self.assertEqual((self.root / "b.bin").read_bytes(), b"\x00\x01")
        target = self.root / "target"
        (self.root / "link").symlink_to(target)
        with self.assertRaises(FileExistsError):
            private_io.write_exclusive(self.root / "link", "x")
        self.assertFalse(target.exists())

    def test_atomic_write_replaces_with_0600_and_leaves_no_temporary_file(self):
        path = self.root / "f.txt"
        path.write_text("old")
        path.chmod(0o644)
        private_io.atomic_write(path, "new")
        self.assertEqual(path.read_text(), "new")
        self.assertEqual(mode(path), 0o600)
        self.assertEqual([item.name for item in self.root.iterdir()], ["f.txt"])

    def test_atomic_write_without_replace_never_overwrites(self):
        path = self.root / "f.txt"
        private_io.atomic_write(path, "first", replace=False)
        self.assertEqual(mode(path), 0o600)
        with self.assertRaises(FileExistsError):
            private_io.atomic_write(path, "second", replace=False)
        self.assertEqual(path.read_text(), "first")
        self.assertEqual([item.name for item in self.root.iterdir()], ["f.txt"])

    def test_atomic_write_replaces_a_symlink_instead_of_following_it(self):
        target = self.root / "target"
        target.write_text("keep")
        link = self.root / "link"
        link.symlink_to(target)
        private_io.atomic_write(link, "new")
        self.assertFalse(link.is_symlink())
        self.assertEqual(target.read_text(), "keep")

    def test_git_would_track_follows_check_ignore(self):
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".gitignore").write_text(".local/\n")
        self.assertTrue(private_io.git_would_track(repo / "out" / "deeper"))
        self.assertFalse(private_io.git_would_track(repo / ".local" / "deeper"))
        self.assertFalse(private_io.git_would_track(self.root / "outside"))

    def make_repo(self):
        repo = (self.root / "repo").resolve()
        (repo / "scripts").mkdir(parents=True)
        (repo / "tracked").mkdir()
        (repo / ".local").mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".gitignore").write_text(".local/\n")
        return repo

    def test_git_would_track_resolves_relative_paths_from_a_subdirectory(self):
        repo = self.make_repo()
        old = Path.cwd()
        os.chdir(repo / "scripts")
        self.addCleanup(os.chdir, old)
        self.assertTrue(private_io.git_would_track("../x"))
        self.assertTrue(private_io.git_would_track("../tracked/new"))
        self.assertFalse(private_io.git_would_track("../.local/x"))

    def test_git_would_track_follows_a_symlink_from_an_ignored_directory(self):
        repo = self.make_repo()
        (repo / ".local" / "link").symlink_to(repo / "tracked")
        self.assertTrue(private_io.git_would_track(repo / ".local" / "link" / "out"))

    def test_git_would_track_is_independent_of_the_working_directory(self):
        repo = self.make_repo()
        old = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        self.assertTrue(private_io.git_would_track(repo / "tracked" / "x"))
        self.assertFalse(private_io.git_would_track(repo / ".local" / "x"))
        self.assertFalse(private_io.git_would_track("outside-any-repo"))

    def test_git_would_track_raises_on_an_unexpected_git_failure(self):
        repo = self.make_repo()
        failed = subprocess.CompletedProcess([], 128, "", "fatal: synthetic failure")
        ok = subprocess.CompletedProcess([], 0, "true\n", "")
        with unittest.mock.patch.object(private_io, "_git", side_effect=[ok, failed]):
            with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                private_io.git_would_track(repo / "tracked" / "x")


class ConfigLockTests(unittest.TestCase):
    def test_lock_is_exclusive_private_and_released_on_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            with local_env.agentsview_config_lock(config, "synthetic-command"):
                self.assertEqual(mode(str(config) + ".lock"), 0o600)
                with self.assertRaisesRegex(RuntimeError, "busy; retry synthetic-command"):
                    with local_env.agentsview_config_lock(config, "synthetic-command"):
                        self.fail("the lock must be held")
            with local_env.agentsview_config_lock(config, "synthetic-command"):
                pass


class ScriptLoaderTests(unittest.TestCase):
    def test_loads_a_hyphenated_script_once_under_an_underscore_name(self):
        first = script_loader.load_script("tool-health.py")
        self.assertEqual(first.__name__, "tool_health")
        self.assertIs(sys.modules["tool_health"], first)
        self.assertIs(script_loader.load_script("tool-health.py"), first)

    def test_a_script_that_fails_to_load_is_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad-script.py"
            bad.write_text("raise RuntimeError('boom')\n")
            with self.assertRaisesRegex(RuntimeError, "boom"):
                script_loader.load_script(bad)
            self.assertNotIn("bad_script", sys.modules)

    def test_a_missing_script_is_a_clear_error(self):
        with self.assertRaises(FileNotFoundError):
            script_loader.load_script("no-such-script.py")


if __name__ == "__main__":
    unittest.main()

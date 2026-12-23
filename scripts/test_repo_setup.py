import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

import env_core
import handoff
import local_env
import repo_setup
import services
import test_support


class RepoSetupTests(test_support.LocalEnvironmentCase):
    """init-repo binds Forge, roborev and Kata to the repo_init step runner."""

    def test_init_repo_command_passes_options_and_propagates_the_exit_status(self):
        repo = self.root / "repo"
        for status in (0, 1):
            with patch.object(repo_setup, "init_repo", return_value=status) as init, \
                    patch.object(sys, "argv", ["local_env.py", "init-repo", str(repo), "--project", "demo",
                                               "--skip-kata", "--remove-guard"]):
                self.assertEqual(local_env.main(), status)
            init.assert_called_once_with(repo, project="demo", skip_kata=True, remove_guard=True)

    def test_init_repo_registers_through_forge_and_degrades_when_forge_is_down(self):
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        init_services = local_env.init_repo_services()
        with patch.object(services, "forge_probe", return_value=None), \
                self.assertRaises(local_env.repo_init_module().ServiceUnavailable):
            init_services.register(repo.resolve())
        with patch.object(services, "forge_probe", return_value={"version": "1"}), \
                patch.object(services, "api", return_value={"projects": [{"local_path": str(repo)}]}):
            self.assertEqual(init_services.register(repo.resolve())[0], "SKIP")
        with patch.object(services, "forge_probe", return_value={"version": "1"}), \
                patch.object(services, "api", return_value={"projects": []}), \
                patch.object(services, "register_project") as register:
            self.assertEqual(init_services.register(repo.resolve())[0], "OK")
        register.assert_called_once_with(repo.resolve())

    def test_init_repo_runs_native_roborev_and_kata_in_the_managed_environment(self):
        repo = self.root / "repo"
        repo.mkdir()
        binary = self.root / "roborev"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        init_services = local_env.init_repo_services()
        done = MagicMock(returncode=0, stdout="", stderr="")
        with patch.object(env_core, "roborev_binary", return_value=binary), \
                patch.object(subprocess, "run", return_value=done) as run:
            init_services.roborev_init(repo)
        self.assertEqual(run.call_args.args[0], [str(binary), "init", "--no-daemon", "--binary", str(binary)])
        self.assertEqual(run.call_args.kwargs["cwd"], repo)
        self.assertEqual(run.call_args.kwargs["env"]["ROBOREV_DATA_DIR"], str(self.state / "roborev"))
        down = MagicMock(returncode=7, stdout="", stderr="kata: selected daemon is unavailable while connecting")
        with patch.object(os, "access", return_value=True), \
                patch.object(subprocess, "run", return_value=down) as run, \
                self.assertRaises(local_env.repo_init_module().ServiceUnavailable):
            init_services.kata_init(repo, "demo")
        self.assertEqual(run.call_args.args[0][1:], ["init", "--project", "demo"])
        self.assertEqual(run.call_args.kwargs["env"]["KATA_SERVER"], local_env.KATA_URL)

    def test_init_repo_reads_the_forge_kata_mapping_for_the_project(self):
        init_services = local_env.init_repo_services()
        listing = {"projects": [{"project_name": "demo", "status": "mapped",
                                 "repo": {"repo_path": "GSA/Demo"}},
                                {"project_name": "other", "status": "unmapped"}]}
        with patch.object(services, "forge_probe", return_value={"version": "1"}), \
                patch.object(handoff, "handoff_get", return_value=listing):
            self.assertEqual(init_services.kata_mapping("demo"), ("mapped", "gsa/demo"))
            self.assertEqual(init_services.kata_mapping("other"), ("unmapped", ""))
            self.assertEqual(init_services.kata_mapping("absent"), ("", ""))


if __name__ == "__main__":
    unittest.main()

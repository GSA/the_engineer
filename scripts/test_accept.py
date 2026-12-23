import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

import accept
import env_core
import local_env
import services
import test_support


class AcceptanceTests(test_support.LocalEnvironmentCase):
    def accepted_host(self):
        home = self.root / "home"
        (home / ".local/bin").mkdir(parents=True)
        for name in ("kata", "roborev"):
            (home / ".local/bin" / name).symlink_to(local_env.RUNTIME_ROOT / {
                "kata": "kata/kata", "roborev": "roborev/bin/roborev"}[name])
        (home / ".roborev").symlink_to(self.state / "roborev")
        settings = json.loads(local_env.private_read(self.state / "pi/settings.json"))
        settings["packages"] = [*settings.get("packages", []), *local_env.PI_EXTENSIONS]
        local_env.json_write(self.state / "pi/settings.json", settings, replace=True)
        self.provider()
        self.key()
        local_env.private_dir(self.state / "gh")
        local_env.private_write(self.state / "gh/hosts.yml", "github.com:\n    user: synthetic\n")
        servers = json.loads(local_env.private_read(self.state / "pi/mcp.json"))["mcpServers"]
        mcp = "".join(f"{name}: connected, 1 tools (direct)\n" for name in servers)
        patch.object(accept, "accept_command_output", side_effect=lambda command: {
            "submodule": " abc forge (v1)\n abc kata (v1)\n",
            "mcp": mcp}[command]).start()
        patch.object(accept, "accept_binaries", return_value=[]).start()
        for name in ("managed_kata", "managed_agentsview", "managed_roborev", "managed_forge"):
            patch.object(services, name, return_value={"pid": 1}).start()
        return home

    def run_accept(self, home, repos=()):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            failures = local_env.accept(home=home, repos=repos)
        return failures, output.getvalue()

    def test_complete_host_passes_without_logging_credentials(self):
        home = self.accepted_host()
        failures, output = self.run_accept(home)
        self.assertEqual(failures, [], output)
        self.assertNotIn("test-only-token", output)
        self.assertNotIn("synthetic", output)
        for name in ("pi", "pi-extensions", "submodules", "native-links", "mcp",
                     "service:kata", "service:forge", "usai-provider", "usai-key", "github-login"):
            self.assertIn(f"PASS {name}", output)

    def test_host_without_librarian_passes_and_reports_it_as_optional(self):
        home = self.accepted_host()
        local_env.json_write(self.state / "pi/mcp.json", {"mcpServers": {
            name: value for name, value in json.loads(
                (self.state / "pi/mcp.json").read_text())["mcpServers"].items()
            if name != "the-librarian"}}, replace=True)
        failures, output = self.run_accept(home)
        self.assertEqual(failures, [], output)
        self.assertIn("SKIP librarian", output)

    def test_missing_credentials_services_and_drift_are_each_reported(self):
        home = self.accepted_host()
        (self.state / "secrets/usai-api-key").unlink()
        (self.state / "gh/hosts.yml").unlink()
        (home / ".roborev").unlink()
        patch.object(services, "managed_forge", side_effect=RuntimeError("not active")).start()
        patch.object(accept, "accept_command_output", side_effect=lambda command: {
            "submodule": "+abc forge (v1)\n",
            "mcp": "kata: failed\n"}[command]).start()
        failures, output = self.run_accept(home)
        self.assertEqual(set(failures), {"submodules", "native-links", "mcp", "service:forge",
                                         "usai-key", "github-login"})
        self.assertIn("set-key", output)
        self.assertIn("gh-local.py auth login", output)

    def test_drifted_environment_without_a_saved_forge_binary_fails_acceptance(self):
        home = self.accepted_host()
        path = self.state / "environment.json"
        local_env.json_write(path, {key: value for key, value in json.loads(path.read_text()).items()
                                    if key != "forge_binary"}, replace=True)
        local_env.json_write(self.state / "forge-service.json", {"unit": "engineer-forge.service"}, replace=True)
        failures, output = self.run_accept(home)
        self.assertEqual(failures, ["dev-tools-config"], output)
        self.assertIn("setup --forge-binary", output)
        (self.state / "forge-service.json").unlink()
        self.assertEqual(self.run_accept(home)[0], [])

    def test_explicit_removal_with_service_markers_passes_dev_tools_config(self):
        home = self.accepted_host()
        local_env.json_write(self.state / "forge-service.json", {"unit": "engineer-forge.service"}, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, None, without_dev_tools=True)
        failures, output = self.run_accept(home)
        self.assertNotIn("dev-tools-config", failures, output)

    def test_host_without_dev_tools_needs_only_agentsview_and_github_is_optional(self):
        home = self.accepted_host()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, None, without_dev_tools=True)
        (self.state / "gh/hosts.yml").unlink()
        shutil.rmtree(home / ".local/bin")
        for name in ("managed_kata", "managed_roborev", "managed_forge"):
            patch.object(services, name, side_effect=RuntimeError("not installed")).start()
        patch.object(accept, "accept_command_output", side_effect=lambda command: {
            "submodule": " abc kata (v1)\n", "mcp": "the-librarian: connected\n"}[command]).start()
        failures, output = self.run_accept(home, [self.root])
        self.assertEqual(failures, [], output)
        self.assertIn("PASS service:agentsview", output)
        self.assertIn("SKIP developer tools", output)
        self.assertIn("SKIP github-login", output)
        for name in ("service:forge", "service:kata", "service:roborev", "native-links", "repo:"):
            self.assertNotIn(name, output)

    def test_registered_repo_needs_forge_project_and_roborev_hook(self):
        home = self.accepted_host()
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        with patch.object(services, "api", return_value={"projects": []}):
            failures, _ = self.run_accept(home, [repo])
        self.assertEqual(failures, [f"repo:{repo.resolve()}"])
        hook = repo / ".git/hooks/post-commit"
        hook.write_text("#!/bin/sh\nroborev post-commit\n")
        registered = {"projects": [{"local_path": str(repo)}]}
        with patch.object(services, "api", return_value=registered):
            failures, _ = self.run_accept(home, [repo])
        self.assertEqual(failures, [f"repo:{repo.resolve()}"])
        hook.chmod(0o755)
        with patch.object(services, "api", return_value=registered):
            failures, output = self.run_accept(home, [repo])
        self.assertEqual(failures, [f"repo:{repo.resolve()}"])
        self.assertIn("protected-branch push guard missing", output)
        self.assertIn(f"init-repo {repo.resolve()}", output)
        local_env.repo_init_module().install_guard(repo)
        with patch.object(services, "api", return_value=registered):
            failures, output = self.run_accept(home, [repo])
        self.assertEqual(failures, [], output)

    def test_provider_requires_saved_model_entry(self):
        home = self.accepted_host()
        models = json.loads(local_env.private_read(self.state / "pi/models.json"))
        models["providers"]["usai"]["models"] = []
        local_env.json_write(self.state / "pi/models.json", models, replace=True)
        failures, _ = self.run_accept(home)
        self.assertEqual(failures, ["usai-provider"])

    def test_mcp_requires_every_stack_server_entry(self):
        home = self.accepted_host()
        mcp_path = self.state / "pi/mcp.json"
        for removed in ({"kenn-forge"}, {"kata", "kenn-forge", "the-librarian"}):
            with self.subTest(removed=removed):
                mcp = json.loads(local_env.private_read(mcp_path))
                servers = {name: value for name, value in mcp["mcpServers"].items()
                           if name not in removed}
                local_env.json_write(mcp_path, {**mcp, "mcpServers": servers}, replace=True)
                connected = "".join(f"{name}: connected\n" for name in servers)
                patch.object(accept, "accept_command_output", side_effect=lambda command: {
                    "submodule": " abc kata (v1)\n", "mcp": connected}[command]).start()
                failures, output = self.run_accept(home)
                self.assertEqual(failures, ["mcp"], output)
                self.assertIn("kenn-forge", output)

    def test_accept_does_not_create_missing_state_directories(self):
        home = self.accepted_host()
        shutil.rmtree(self.state / "secrets")
        before = sorted(path for path in self.root.rglob("*"))
        failures, output = self.run_accept(home)
        self.assertEqual(failures, ["usai-key"], output)
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_mcp_probe_does_not_seed_isolated_git_config(self):
        self.accepted_host()
        patch.stopall()
        patch.object(env_core, "STATE", self.state).start()
        patch.object(env_core, "verify_pi", return_value="/usr/bin/pi").start()
        with patch.object(env_core, "seed_isolated_gitconfig") as seed, \
                patch.object(subprocess, "run") as run:
            run.return_value.stdout = ""
            local_env.accept_command_output("mcp")
        seed.assert_not_called()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/pi", "mcp", "list"])
        self.assertEqual(run.call_args.kwargs.get("cwd"), local_env.RUNTIME_ROOT)


class PolicyTests(test_support.LocalEnvironmentCase):
    """Tests for Pi policy expectations."""

    def test_policy_expectations_per_surface(self):
        private = str(self.state / "pi/AGENTS.md")
        cwd = self.root / "ws"
        override = str(cwd / "AGENTS.override.md")
        coder = {"sections": ["project_context", "skills", "forge_workspace"],
                 "context_files": [private, override], "skills": ["using-superpowers"],
                 "superpowers_bootstrap": True}
        self.assertEqual(local_env.policy_failures("forge", coder, cwd), [])
        self.assertIn("Forge workspace policy loads outside a Forge workspace",
                      local_env.policy_failures("private", coder, cwd))
        self.assertEqual(local_env.policy_failures("forge", {**coder, "context_files": []}, cwd),
                         ["private Pi AGENTS.md is not loaded", "AGENTS.override.md is not loaded"])
        self.assertEqual(len(local_env.policy_failures("review", coder, cwd)), 5)
        isolated = {"sections": ["tools", "cwd"], "context_files": [], "skills": [],
                    "superpowers_bootstrap": False}
        self.assertEqual(local_env.policy_failures("review", isolated, cwd), [])
        self.assertIn("Superpowers is not loaded", local_env.policy_failures("private", isolated, cwd))
        Path(private).write_text("stale\n")
        self.assertIn("private Pi coder contract differs from scripts/pi-coder-contract.md; rerun setup",
                      local_env.policy_failures("forge", coder, cwd))
        Path(private).unlink()
        self.assertIn(f"private Pi coder contract {private} is missing",
                      local_env.policy_failures("forge", coder, cwd))


if __name__ == "__main__":
    unittest.main()

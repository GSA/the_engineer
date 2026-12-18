import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.parse
import urllib.request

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

    def test_init_repo_command_passes_options_and_propagates_the_exit_status(self):
        repo = self.root / "repo"
        for status in (0, 1):
            with patch.object(accept, "init_repo", return_value=status) as init, \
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
                patch.object(accept, "handoff_get", return_value=listing):
            self.assertEqual(init_services.kata_mapping("demo"), ("mapped", "gsa/demo"))
            self.assertEqual(init_services.kata_mapping("other"), ("unmapped", ""))
            self.assertEqual(init_services.kata_mapping("absent"), ("", ""))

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


class HandoffTests(unittest.TestCase):
    """verify-handoff joins Forge, Kata, AgentsView and roborev records read-only."""

    def setUp(self):
        private = test_support.private_environment(self)
        root = private.root
        self.addCleanup(patch.stopall)
        self.worktree = root / "worktree"
        subprocess.run(["git", "init", "-q", "-b", "kenn-forge/kata/t1", str(self.worktree)], check=True)
        subprocess.run(["git", "-C", str(self.worktree), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "c"], check=True)
        self.sha = subprocess.run(["git", "-C", str(self.worktree), "rev-parse", "HEAD"],
                                  text=True, capture_output=True, check=True).stdout.strip()
        self.state = private.state
        sessions = self.state / "pi/sessions/--worktree--"
        sessions.mkdir(parents=True)
        (sessions / "2026-11-01T00-00-00-000Z_sess-1.jsonl").touch()
        kata = {"daemon_id": "local", "project_uid": "P1", "issue_uid": "I1",
                "qualified_id": "proj#t1", "title": "Task one"}
        self.data = {
            ("forge", "/workspaces/ws1"): {
                "id": "ws1", "item_type": "kata_task", "repo_owner": "gsa", "repo_name": "repo",
                "git_head_ref": "kenn-forge/kata/t1", "worktree_path": str(self.worktree),
                "kata": kata},
            ("forge", "/kata/daemons/local/issues/I1"): {
                "daemon_health": "connected", "detail": {"issue": {"uid": "I1", "title": "Task one"}}},
            ("forge", "/kata/project-mappings"): {"daemon_id": "local", "projects": [
                {"project_uid": "P1", "status": "mapped", "repo": {"repo_path": "gsa/repo"}}]},
            ("forge", "/workspaces/ws1/agent-sessions"): {"sessions": [
                {"agent": "pi", "session_id": "sess-1", "target_key": "pi"}]},
            ("agentsview", "/sessions/pi:sess-1"): {"id": "pi:sess-1", "cwd": str(self.worktree)},
            ("roborev", "/jobs"): {"jobs": [
                {"id": 7, "git_ref": f"abc..{self.sha}", "status": "done", "verdict": "F",
                 "closed": False, "worktree_path": str(self.worktree),
                 "web_url": "http://127.0.0.1:17374/reviews/7"}]},
            ("roborev", "/comments?job_id=7"): {"responses": [{"response": "finding fixed in def"}]},
        }
        self.requests = []

        def get(service, path, headers=None):
            self.requests.append((service, path, headers))
            if path.startswith("/jobs"):
                cursor = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("cursor")
                key = (service, f"/jobs#{cursor[0]}" if cursor else "/jobs")
            else:
                key = (service, path)
            if key not in self.data:
                raise urllib.error.HTTPError(path, 404, "not found", {}, None)
            return self.data[key]
        patch.object(accept, "handoff_get", side_effect=get).start()

    def run_verify(self, commit=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            failures = local_env.verify_handoff("ws1", commit)
        return failures, output.getvalue()

    def test_complete_kata_handoff_passes_and_reports_review_ui_gap(self):
        failures, output = self.run_verify()
        self.assertEqual(failures, [], output)
        for name in ("task-detail", "task-mapping", "worktree", "pi-launch", "agentsview",
                     "resume", "review-job", "review-disposition"):
            self.assertIn(f"PASS {name}", output)
        self.assertIn("GAP native-review-ui", output)
        self.assertIn("reviews/7", output)

    def test_pull_request_workspace_has_native_review_ui(self):
        self.data[("forge", "/workspaces/ws1")]["item_type"] = "pull_request"
        failures, output = self.run_verify()
        self.assertEqual(failures, [], output)
        self.assertIn("PASS native-review-ui", output)

    def test_undisposed_failing_review_fails(self):
        self.data[("roborev", "/comments?job_id=7")] = {"responses": []}
        failures, output = self.run_verify()
        self.assertEqual(failures, ["review-disposition"], output)

    def test_passing_or_closed_review_needs_no_comment(self):
        self.data[("roborev", "/comments?job_id=7")] = {"responses": []}
        self.data[("roborev", "/jobs")]["jobs"][0]["verdict"] = "P"
        self.assertEqual(self.run_verify()[0], [])
        job = self.data[("roborev", "/jobs")]["jobs"][0]
        job.update(verdict="F", closed=True)
        self.assertEqual(self.run_verify()[0], [])

    def test_review_must_cover_exact_commit_in_this_worktree(self):
        failures, output = self.run_verify(commit="f" * 40)
        self.assertEqual(failures, ["review-job", "review-disposition"], output)
        self.data[("roborev", "/jobs")]["jobs"][0]["worktree_path"] = "/elsewhere"
        self.assertEqual(self.run_verify()[0], ["review-job", "review-disposition"])

    def test_each_linkage_break_is_reported_separately(self):
        self.data[("forge", "/kata/daemons/local/issues/I1")]["detail"]["issue"]["title"] = "Other"
        self.data[("forge", "/kata/project-mappings")]["projects"][0]["repo"]["repo_path"] = "gsa/x"
        self.data[("forge", "/workspaces/ws1/agent-sessions")]["sessions"][0]["agent"] = "claude"
        del self.data[("agentsview", "/sessions/pi:sess-1")]
        failures, _ = self.run_verify()
        self.assertEqual(failures, ["task-detail", "task-mapping", "pi-launch", "agentsview", "resume"])

    def test_branch_mismatch_and_missing_resume_file_fail(self):
        self.data[("forge", "/workspaces/ws1")]["git_head_ref"] = "other"
        for path in (self.state / "pi/sessions").rglob("*.jsonl"):
            path.unlink()
        failures, _ = self.run_verify()
        self.assertEqual(failures, ["worktree", "resume"])

    def test_only_get_requests_are_made(self):
        self.run_verify()
        self.assertTrue(self.requests)
        jobs = [path for _, path, _ in self.requests if path.startswith("/jobs")]
        self.assertEqual(jobs, ["/jobs?branch=kenn-forge%2Fkata%2Ft1&status=done"
                                "&exclude_job_type=fix&limit=200"])

    def test_project_mapping_uses_workspace_daemon(self):
        self.run_verify()
        headers = [h for _, path, h in self.requests if path == "/kata/project-mappings"]
        self.assertEqual(headers, [{"X-Kenn-Forge-Kata-Daemon": "local"}])
        self.data[("forge", "/kata/project-mappings")]["daemon_id"] = "other"
        self.assertEqual(self.run_verify()[0], ["task-mapping"])

    def test_review_lookup_follows_pages_and_skips_fix_jobs(self):
        review = self.data[("roborev", "/jobs")]["jobs"][0]
        fix = {**review, "id": 8, "job_type": "fix", "verdict": "F"}
        self.data[("roborev", "/jobs")] = {"jobs": [fix], "has_more": True, "next_cursor": "c2"}
        self.data[("roborev", "/jobs#c2")] = {"jobs": [review], "has_more": False}
        failures, output = self.run_verify()
        self.assertEqual(failures, [], output)
        self.assertIn("job 7", output)


if __name__ == "__main__":
    unittest.main()

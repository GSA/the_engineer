import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tomllib
from unittest.mock import MagicMock, patch

import local_env
import test_support


class PiLauncherTests(test_support.LocalEnvironmentCase):
    """Tests for the Pi, GitHub CLI and terminal launchers."""

    def test_forge_kata_workspace_exports_tracked_kata_ref(self):
        self.provider()
        self.key()
        cwd = self.root / "ws"
        cwd.mkdir()
        os.chdir(cwd)
        override = cwd / "AGENTS.override.md"
        override.write_text(
            "## Source Item\n- Source kind: Kata task\n- Short ID: tvbf\n"
            "- Qualified ID: the_engineer#tvbf\n- Title: <untrusted-source-text>x</untrusted-source-text>\n"
        )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KATA_REF", None)
            _, env = local_env.pi_launch([])
            self.assertEqual(env["KATA_REF"], "the_engineer#tvbf")
            with patch.dict(os.environ, {"KATA_REF": "other#abcd"}):
                _, env = local_env.pi_launch([])
            self.assertEqual(env["KATA_REF"], "other#abcd")
            for text in ("## Source Item\n- Source kind: GitHub issue\n- Qualified ID: the_engineer#tvbf\n",
                         "## Source Item\n- Source kind: Kata task\n- Qualified ID: --as attacker\n",
                         "# Not a workspace\n"):
                with self.subTest(text=text):
                    override.write_text(text)
                    _, env = local_env.pi_launch([])
                    self.assertNotIn("KATA_REF", env)
            override.unlink()
            _, env = local_env.pi_launch([])
            self.assertNotIn("KATA_REF", env)

    def test_forge_workspaces_get_private_scratch_directories(self):
        self.provider()
        self.key()
        envs = {}
        for workspace in ("aaaa1111", "bbbb2222"):
            with patch.dict(os.environ, {"KENN_FORGE_RUNTIME_SESSION_KEY": f"{workspace}_session"}):
                _, envs[workspace] = local_env.pi_launch([])
        first, second = (envs[name] for name in ("aaaa1111", "bbbb2222"))
        for env in envs.values():
            self.assertEqual(env["TMPDIR"], env["TMP"])
            self.assertEqual(env["TMPDIR"], env["TEMP"])
            self.assertEqual(Path(env["TMPDIR"]).parent, self.state / "tmp")
            self.assertEqual(Path(env["TMPDIR"]).stat().st_mode & 0o077, 0)
        self.assertNotEqual(first["TMPDIR"], second["TMPDIR"])
        (Path(first["TMPDIR"]) / "pr.md").write_text("synthetic body A")
        (Path(second["TMPDIR"]) / "pr.md").write_text("synthetic body B")
        self.assertEqual((Path(first["TMPDIR"]) / "pr.md").read_text(), "synthetic body A")
        # A later session of the same workspace keeps its scratch directory.
        with patch.dict(os.environ, {"KENN_FORGE_RUNTIME_SESSION_KEY": "aaaa1111_other"}):
            _, again = local_env.pi_launch([])
        self.assertEqual(again["TMPDIR"], first["TMPDIR"])

    def test_launch_outside_a_forge_workspace_keeps_the_shared_private_tmp(self):
        self.provider()
        self.key()
        with patch.dict(os.environ):
            os.environ.pop("KENN_FORGE_RUNTIME_SESSION_KEY", None)
            _, env = local_env.pi_launch([])
        self.assertEqual(env["TMPDIR"], str(self.state / "tmp"))
        self.assertNotIn("TMP", env)

    def test_workspace_tmp_ignores_keys_that_cannot_name_a_directory(self):
        for key in ("", "  ", "../escape", "/abs"):
            with self.subTest(key=key):
                self.assertEqual(local_env.workspace_tmp_environment(self.state / "tmp", key), {})

    def test_missing_usai_fails_without_fallback(self):
        with self.assertRaisesRegex(RuntimeError, "no provider fallback"):
            local_env.pi_launch([])

    def test_key_never_enters_the_pi_environment_or_command(self):
        self.provider()
        self.key()
        command, env = local_env.pi_launch(["--no-session", "-p", "Synthetic test"])
        self.assertEqual(command[1:5], ["--provider", "usai", "--model", "demo-model"])
        self.assertNotIn("USAI_API_KEY", env)
        self.assertNotIn("test-only-token", " ".join(command) + " ".join(env.values()))
        self.assertNotIn("USAI_API_KEY", local_env.base_environment())
        self.assertNotIn("test-only-token", (self.state / "pi/models.json").read_text())

    def test_launch_migrates_the_legacy_environment_placeholder(self):
        self.provider()
        self.key()
        path = self.state / "pi/models.json"
        config = json.loads(path.read_text())
        config["providers"]["usai"]["apiKey"] = "${USAI_API_KEY}"
        local_env.json_write(path, config, replace=True)
        _, env = local_env.pi_launch(["--no-session", "-p", "Synthetic test"])
        self.assertNotIn("USAI_API_KEY", env)
        migrated = json.loads(path.read_text())["providers"]["usai"]
        self.assertTrue(migrated["apiKey"].startswith("!"))
        self.assertEqual([entry["id"] for entry in migrated["models"]][0], "demo-model")

    def test_structured_review_loads_only_the_schema_extension(self):
        self.provider()
        self.key()
        installed = local_env.PI_REVIEW_EXTENSION_PATH
        for prefix in ([], ["--extension", local_env.PI_REVIEW_EXTENSION],
                       ["--extension", local_env.LEGACY_PI_REVIEW_EXTENSION]):
            with self.subTest(prefix=prefix):
                command, _ = local_env.pi_launch(
                    ["--mode", "json", *prefix, "--json-schema", "{}", "-p", "--tools", "read"])
                args = command[5:]
                for flag in ("--no-context-files", "--no-extensions", "--no-skills",
                             "--no-prompt-templates", "--no-mcp"):
                    self.assertEqual(args.count(flag), 1, flag)
                self.assertNotIn(local_env.LEGACY_PI_REVIEW_EXTENSION, args)
                self.assertEqual(args.count(str(installed)), 1)
                self.assertEqual(args[args.index(str(installed)) - 1], "--extension")
                self.assertIn("--json-schema", args)

    def test_coding_launch_keeps_policy_resources(self):
        self.provider()
        self.key()
        command, _ = local_env.pi_launch(["--no-session", "-p", "code"])
        for flag in ("--no-context-files", "--no-extensions", "--no-skills"):
            self.assertNotIn(flag, command)

    def test_credential_free_mcp_command(self):
        for subcmd in (["mcp", "list"], ["list"], ["config"]):
            with self.subTest(subcmd=subcmd):
                command, env = local_env.pi_launch(subcmd)
                self.assertEqual(command, ["/usr/bin/pi", *subcmd])
                self.assertNotIn("USAI_API_KEY", env)

    def test_permissive_key_is_rejected(self):
        self.provider()
        self.key()
        (self.state / "secrets/usai-api-key").chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "private regular file"):
            local_env.pi_launch([])

    def test_symlink_key_is_rejected(self):
        self.provider()
        target = self.root / "outside-key"
        target.write_text("test-only-token")
        (self.state / "secrets/usai-api-key").symlink_to(target)
        with self.assertRaises(OSError):
            local_env.pi_launch([])
        with self.assertRaises(OSError):
            local_env.private_write(self.state / "secrets/usai-api-key", "replacement", replace=True)
        self.assertEqual(target.read_text(), "test-only-token")

    def test_model_and_key_overrides_are_rejected(self):
        for flag in ("--api-key", "--api-key=anything", "--provider", "--model=other"):
            with self.subTest(flag=flag), self.assertRaisesRegex(RuntimeError, "saved USAi model"):
                local_env.pi_launch([flag])

    def test_pi_launch_honors_forge_limit_env_without_exceeding_tracked_limits(self):
        self.provider()
        self.key()
        local_env.json_write(self.state / "usai.json", {"model": "gemini-4-argon"}, replace=True)
        path = self.state / "pi/models.json"

        def window():
            entries = json.loads(path.read_text())["providers"]["usai"]["models"]
            return next(e for e in entries if e["id"] == "gemini-4-argon")
        with patch.dict(os.environ, {"ENGINEER_MODEL": "gemini-4-argon", "ENGINEER_MODEL_CONTEXT_WINDOW": "150000",
                                     "ENGINEER_MODEL_MAX_TOKENS": "20000"}):
            local_env.pi_launch(["--no-session"])
        self.assertEqual((window()["contextWindow"], window()["maxTokens"]), (150_000, 20_000))
        with patch.dict(os.environ, {"ENGINEER_MODEL_CONTEXT_WINDOW": "900000"}):
            local_env.pi_launch(["--no-session"])
        self.assertEqual(window()["contextWindow"], 200_000)
        # A limit pinned for another model is ignored.
        with patch.dict(os.environ, {"ENGINEER_MODEL": "claude-sonnet-5.5", "ENGINEER_MODEL_CONTEXT_WINDOW": "1000"}):
            local_env.pi_launch(["--no-session"])
        self.assertEqual(window()["contextWindow"], 200_000)
        for bad in ({"ENGINEER_MODEL_CONTEXT_WINDOW": "lots"}, {"ENGINEER_MODEL_CONTEXT_WINDOW": "0"},
                    {"ENGINEER_MODEL_CONTEXT_WINDOW": "10000", "ENGINEER_MODEL_MAX_TOKENS": "10000"}):
            with self.subTest(bad=bad), patch.dict(os.environ, bad), self.assertRaises(RuntimeError):
                local_env.pi_launch(["--no-session"])

    def test_configure_provider_supports_adversarial_coder_reviewer_pairings_and_rollback(self):
        self.key()
        for coder, reviewer, coder_family, reviewer_family in (
            ("claude-opus-5.5", "gpt-6.1-sol-latest-guardrails-defaultv2", "claude", "openai"),
            ("gpt-6.1-sol-latest-guardrails-defaultv2", "claude-opus-5.5", "openai", "claude"),
            ("gemini-4-argon", "gpt-6.1-sol-latest-guardrails-defaultv2", "gemini", "openai"),
        ):
            with self.subTest(coder=coder, reviewer=reviewer):
                local_env.configure_provider(
                    "https://usai.example.test/v1",
                    coder,
                    "openai-completions",
                    review_model=reviewer,
                )
                usai_cfg = json.loads((self.state / "usai.json").read_text())
                self.assertEqual(usai_cfg, {"model": coder, "review_model": reviewer})
                roborev_cfg = tomllib.loads((self.state / "roborev/config.toml").read_text())
                self.assertEqual(roborev_cfg["default_model"], reviewer)
                self.assertEqual(roborev_cfg["review_model"], reviewer)
                local_env.validate_roborev_config()
                coder_cmd, _ = local_env.pi_launch(["-p", "code"])
                self.assertEqual(coder_cmd[1:5], ["--provider", "usai", "--model", coder])
                reviewer_cmd, _ = local_env.pi_launch(["--model", reviewer, "-p", "--no-session"])
                self.assertEqual(reviewer_cmd[1:5], ["--provider", "usai", "--model", reviewer])
                self.assertEqual(reviewer_cmd[5:], ["-p", "--no-session"])
                argon_cmd, _ = local_env.pi_launch(["--model", "gemini-4-argon", "-p", "--no-session"])
                self.assertEqual(argon_cmd[1:5], ["--provider", "usai", "--model", "gemini-4-argon"])
                carbon_cmd, _ = local_env.pi_launch(["--model", "gemini-4-carbon", "-p", "--no-session"])
                self.assertEqual(carbon_cmd[1:5], ["--provider", "usai", "--model", "gemini-4-carbon"])
                routing = local_env.model_routing()
                self.assertEqual(
                    routing,
                    {
                        "coder_model": coder,
                        "coder_family": coder_family,
                        "reviewer_model": reviewer,
                        "reviewer_family": reviewer_family,
                        "paired_adversarial": True,
                    },
                )
        local_env.configure_provider(
            "https://usai.example.test/v1",
            "claude-opus-5.5",
            "openai-completions",
        )
        self.assertEqual(json.loads((self.state / "usai.json").read_text()), {"model": "claude-opus-5.5"})
        roborev_cfg = tomllib.loads((self.state / "roborev/config.toml").read_text())
        self.assertNotIn("default_model", roborev_cfg)
        self.assertNotIn("review_model", roborev_cfg)
        local_env.validate_roborev_config()
        with self.assertRaisesRegex(RuntimeError, "saved USAi model"):
            local_env.pi_launch(["--model", "gpt-6.1-sol-latest-guardrails-defaultv2"])


class TerminalAndGithubLauncherTests(test_support.PrivateStateCase):
    """Tests for the terminal, GitHub CLI and exec launchers, which need only private state."""

    def test_terminal_uses_separate_private_socket_and_native_copilot_home(self):
        with patch.object(shutil, "which", return_value="/usr/bin/tmux"), \
                patch.dict(os.environ, {
                    "USAI_API_KEY": "test-only-token", "GITHUB_TOKEN": "test-only-token",
                    "TMUX": "foreign-server", "KATA_REF": "foreign-task",
                }):
            command, env = local_env.terminal_launch("open", "pi")
        self.assertEqual(command, [
            "/usr/bin/tmux", "-S", str(self.state / "runtime/terminal/tmux.sock"),
            "-f", str(local_env.ROOT / "scripts/terminal.tmux.conf"),
            "new-session", "-A", "-s", "pi", "-c", str(local_env.ROOT),
        ])
        self.assertEqual((self.state / "runtime/terminal").stat().st_mode & 0o777, 0o700)
        self.assertEqual(env["HOME"], str(Path.home()))
        self.assertEqual(env["PI_CODING_AGENT_DIR"], str(self.state / "pi"))
        for variable in ("USAI_API_KEY", "GITHUB_TOKEN", "TMUX", "KATA_REF"):
            self.assertNotIn(variable, env)
        self.assertNotIn("test-only-token", " ".join(command))
        self.assertEqual(local_env.base_environment()["HOME"], str(self.state / "home"))

    def test_terminal_preserves_native_xdg_paths_without_changing_settings(self):
        before = (self.state / "environment.json").read_bytes()
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": "/test/config"}):
            _, env = local_env.terminal_launch("open")
        self.assertEqual(env["XDG_CONFIG_HOME"], "/test/config")
        self.assertEqual((self.state / "environment.json").read_bytes(), before)

    def test_terminal_stops_only_exact_named_session(self):
        command, _ = local_env.terminal_launch("stop", "pi")
        self.assertEqual(command[-3:], ["kill-session", "-t", "=pi"])
        command, _ = local_env.terminal_launch("list")
        self.assertIn("list-sessions", command)
        self.assertNotIn("new-session", command)

    def test_terminal_rejects_invalid_actions_and_session_targets(self):
        for name in ("-pi", "pi;echo"):
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "session names"):
                local_env.terminal_launch("stop", name)
        with self.assertRaisesRegex(RuntimeError, "terminal action"):
            local_env.terminal_launch("kill-server")
        with patch.object(shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "tmux is missing"):
                local_env.terminal_launch("open")

    def test_terminal_rejects_symlink_or_regular_file_as_socket(self):
        local_env.terminal_launch("list")
        path = self.state / "runtime/terminal/tmux.sock"
        path.symlink_to(self.state / "environment.json")
        with self.assertRaisesRegex(RuntimeError, "owned tmux socket"):
            local_env.terminal_launch("open")
        path.unlink()
        path.touch()
        with self.assertRaisesRegex(RuntimeError, "owned tmux socket"):
            local_env.terminal_launch("list")

    def test_exec_launcher_executes_the_launch_with_a_private_umask(self):
        launch = MagicMock(return_value=(["/x/tool", "a"], {"K": "v"}))
        with patch.object(os, "umask") as umask, patch.object(os, "execve") as execute:
            local_env.exec_launcher(launch, "a", "b")
        launch.assert_called_once_with("a", "b")
        umask.assert_called_once_with(0o077)
        execute.assert_called_once_with("/x/tool", ["/x/tool", "a"], {"K": "v"})

    def test_exec_launcher_reports_launch_errors_and_exits_1(self):
        for error in (RuntimeError("no key"), OSError("denied"), subprocess.SubprocessError("boom")):
            stderr = io.StringIO()
            with patch.object(os, "execve") as execute, contextlib.redirect_stderr(stderr), \
                    self.assertRaises(SystemExit) as result:
                local_env.exec_launcher(MagicMock(side_effect=error))
            self.assertEqual(result.exception.code, 1)
            self.assertEqual(stderr.getvalue(), f"ERROR: {error}\n")
            execute.assert_not_called()

    def test_terminal_entrypoint_executes_scoped_command(self):
        with patch.object(sys, "argv", ["terminal-local.py", "list"]), \
                patch.object(os, "execve") as execute, \
                patch.object(os, "umask", return_value=0o077), \
                patch.object(os, "chdir") as chdir:
            with self.assertRaises(SystemExit) as exit_result:
                runpy.run_path(str(local_env.ROOT / "scripts/terminal-local.py"), run_name="__main__")
        self.assertIsNone(exit_result.exception.code)
        self.assertIn("list-sessions", execute.call_args.args[1])
        chdir.assert_not_called()

    def test_terminal_entrypoint_refuses_noninteractive_open(self):
        with patch.object(sys, "argv", ["terminal-local.py", "open"]), \
                patch.object(sys.stdin, "isatty", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exit_result:
                runpy.run_path(str(local_env.ROOT / "scripts/terminal-local.py"), run_name="__main__")
        self.assertEqual(exit_result.exception.code, 2)

    def test_github_cli_uses_private_profile_without_inherited_tokens(self):
        with patch.object(Path, "is_file", return_value=True):
            with patch.object(os, "access", return_value=True):
                with patch.dict(os.environ, {"GH_TOKEN": "not-inherited",
                                             "GITHUB_TOKEN": "not-inherited",
                                             "USAI_API_KEY": "not-inherited"}):
                    command, env = local_env.github_cli_launch(["api", "user"])
        self.assertEqual(command, [str(local_env.GH_BINARY), "api", "user"])
        self.assertEqual(env["GH_CONFIG_DIR"], str(self.state / "gh"))
        self.assertNotIn("GH_PROMPT_DISABLED", env)
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "USAI_API_KEY"):
            self.assertNotIn(name, env)
        self.assertEqual((self.state / "gh").stat().st_mode & 0o777, 0o700)

    def test_github_cli_rejects_missing_tool(self):
        with patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "bootstrap-toolchains"):
                local_env.github_cli_launch(["--version"])


if __name__ == "__main__":
    unittest.main()

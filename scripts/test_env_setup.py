import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tomllib
from unittest.mock import patch

import env_core
import local_env
import usai
import test_support


class EnvSetupTests(test_support.LocalEnvironmentCase):
    """Tests for setup, provider, Forge agent launchers, extensions and the coder contract."""

    def test_setup_persists_launchers_from_canonical_runtime_checkout(self):
        wrapper = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        self.assertIn(wrapper, (self.state / "forge/config.toml").read_text())
        self.assertIn(wrapper, (self.state / "roborev/config.toml").read_text())
        if local_env.RUNTIME_ROOT != local_env.ROOT:
            source_wrapper = str(local_env.ROOT / "scripts/pi-local.py")
            self.assertNotIn(source_wrapper, (self.state / "forge/config.toml").read_text())
            self.assertNotIn(source_wrapper, (self.state / "roborev/config.toml").read_text())

    def test_setup_writes_roborev_defaults_in_the_first_config_without_a_rewrite(self):
        path = self.state / "roborev/config.toml"
        path.unlink()
        writes = []
        real_write = local_env.private_write

        def record(target, text, **options):
            if target == path:
                writes.append(text)
            return real_write(target, text, **options)

        with patch.object(env_core, "private_write", record), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(len(writes), 1)
        config = tomllib.loads(path.read_text())
        for workflow in ("review", "refine", "fix"):
            self.assertEqual(config[f"{workflow}_min_severity"], "medium")
        self.assertTrue(config["auto_close_passing_reviews"])
        self.assertEqual(config["default_agent"], "pi")

    def test_setup_installs_missing_roborev_defaults_in_existing_config(self):
        path = self.state / "roborev/config.toml"
        original = (
            '# retained configuration\n'
            'default_model = "custom-reviewer"\n'
            '[web]\nlisten = "127.0.0.1:17374"\n'
        )
        local_env.private_write(path, original, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        raw = path.read_text()
        config = tomllib.loads(raw)
        for workflow in ("review", "refine", "fix"):
            self.assertEqual(config[f"{workflow}_min_severity"], "medium")
        self.assertTrue(config["auto_close_passing_reviews"])
        self.assertEqual(config["default_model"], "custom-reviewer")
        self.assertEqual(config["web"]["listen"], "127.0.0.1:17374")
        self.assertTrue(raw.endswith(original))
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(path.read_text(), raw)

    def test_setup_preserves_explicit_roborev_policy_overrides(self):
        path = self.state / "roborev/config.toml"
        local_env.private_write(path, (
            'review_min_severity = "high"\n'
            'refine_min_severity = ""\n'
            'auto_close_passing_reviews = false\n'
            '[web]\nlisten = "127.0.0.1:17374"\n'
        ), replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        config = tomllib.loads(path.read_text())
        self.assertEqual(config["review_min_severity"], "high")
        self.assertEqual(config["refine_min_severity"], "")
        self.assertEqual(config["fix_min_severity"], "medium")
        self.assertFalse(config["auto_close_passing_reviews"])

    def test_setup_migrates_managed_launcher_from_a_deleted_other_worktree(self):
        stale = str(local_env.RUNTIME_ROOT / ".local/environment/forge/worktrees/host/repo/deleted/scripts/pi-local.py")
        canonical = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        paths = (self.state / "forge/config.toml", self.state / "roborev/config.toml")
        for path in paths:
            local_env.private_write(
                path, path.read_text().replace(canonical, stale) + "\n# retained edit\n",
                replace=True,
            )
        with patch.object(env_core, "ROOT", local_env.RUNTIME_ROOT), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        for path in paths:
            content = path.read_text()
            self.assertIn(canonical, content)
            self.assertNotIn(stale, content)
            self.assertIn("# retained edit", content)

    def test_setup_migrates_launchers_in_the_indented_toml_forge_writes(self):
        stale = str(local_env.RUNTIME_ROOT / ".local/environment/forge/worktrees/host/repo/deleted/scripts/pi-local.py")
        canonical = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        forge = self.state / "forge/config.toml"
        roborev = self.state / "roborev/config.toml"
        local_env.private_write(forge, (
            "# retained comment\n"
            "[[agents]]\n"
            '  key = "pi"\n'
            '  label = "Pi"\n'
            f'  command = [ "{stale}" ]\n'
            "[[agents]]\n"
            '  command = ["' + stale + '", "--model", "gemini-4-argon"]\n'
            '  key = "pi-argon"\n'
            "[[agents]]\n"
            '  key = "claude"\n'
            f'  command = ["{stale}"]\n'
        ), replace=True)
        local_env.private_write(
            roborev, roborev.read_text().replace(f'"{canonical}"', f'"{stale}"'), replace=True)
        with patch.object(env_core, "ROOT", local_env.RUNTIME_ROOT), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        agents = {agent["key"]: agent for agent in tomllib.loads(forge.read_text())["agents"]}
        self.assertEqual(agents["pi-sonnet"]["command"], [canonical])
        self.assertEqual(agents["pi"], {"key": "pi", "enabled": False})
        self.assertEqual(agents["pi-argon"]["command"], [canonical, "--model", "gemini-4-argon"])
        self.assertEqual(agents["claude"]["command"], [stale])
        self.assertIn("# retained comment", forge.read_text())
        self.assertEqual(tomllib.loads(roborev.read_text())["pi_cmd"], canonical)

    def test_setup_preserves_custom_pi_launcher_commands(self):
        forge = self.state / "forge/config.toml"
        roborev = self.state / "roborev/config.toml"
        forge_content = forge.read_text().replace(
            f'command = [{json.dumps(str(local_env.RUNTIME_ROOT / "scripts/pi-local.py"))}]',
            'command = ["/opt/company-agent/scripts/pi-local.py"]',
        )
        roborev_content = roborev.read_text().replace(
            f'pi_cmd = {json.dumps(str(local_env.RUNTIME_ROOT / "scripts/pi-local.py"))}',
            'pi_cmd = "/opt/review-agent/scripts/pi-local.py"',
        )
        local_env.private_write(forge, forge_content, replace=True)
        local_env.private_write(roborev, roborev_content, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertIn('command = ["/opt/company-agent/scripts/pi-local.py"]', forge.read_text())
        self.assertIn('pi_cmd = "/opt/review-agent/scripts/pi-local.py"', roborev.read_text())

    def test_setup_without_dev_tools_configures_no_forge_or_kata_and_can_add_them_later(self):
        state = self.root / "basic-environment"
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        with patch.object(env_core, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(None, None)
            self.assertNotIn("forge_binary", json.loads((state / "environment.json").read_text()))
            self.assertEqual(json.loads((state / "pi/mcp.json").read_text())["mcpServers"], {})
            self.assertFalse((state / "pi/extensions/forge-workspace").exists())
            self.assertEqual(local_env.installed_services(), ("agentsview",))
            local_env.setup(None, self.binary)
            self.assertEqual(set(json.loads((state / "pi/mcp.json").read_text())["mcpServers"]),
                             {"kata", "kenn-forge"})
            self.assertTrue((state / "pi/extensions/forge-workspace/index.ts").is_file())
            self.assertEqual(local_env.installed_services(), local_env.SERVICES)

    def test_setup_without_forge_binary_keeps_the_saved_developer_tools(self):
        """A rerun that names no Forge binary (for example to rebind a Librarian) is not a removal."""
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        before = {name: (self.state / name).read_bytes()
                  for name in ("environment.json", "pi/mcp.json")}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            local_env.setup(self.corpus, None)
        self.assertEqual({name: (self.state / name).read_bytes() for name in before}, before)
        self.assertIn("forge_binary", json.loads((self.state / "environment.json").read_text()))
        self.assertEqual(set(json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]),
                         {"the-librarian", "kata", "kenn-forge"})
        self.assertTrue((self.state / "pi/extensions/forge-workspace/index.ts").is_file())
        self.assertNotIn("removed", output.getvalue())

    def test_setup_rerun_restores_dropped_pi_bindings_and_keeps_operator_servers(self):
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        path = self.state / "pi/mcp.json"
        mcp = json.loads(path.read_text())
        operator = {"command": "/opt/tool", "args": ["--x"], "exposure": "direct"}
        servers = {name: value for name, value in mcp["mcpServers"].items()
                   if name not in local_env.DEV_TOOL_MCP_SERVERS}
        local_env.json_write(path, {**mcp, "mcpServers": {**servers, "operator": operator}}, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, None)
        restored = json.loads(path.read_text())["mcpServers"]
        self.assertEqual(set(restored), {"the-librarian", "operator", "kata", "kenn-forge"})
        self.assertEqual(restored["operator"], operator)

    def test_setup_restores_pi_bindings_at_the_saved_port_offset(self):
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        patch.object(env_core, "FORGE_MCP_PORT", 19092).start()
        path = self.state / "pi/mcp.json"
        mcp = json.loads(path.read_text())
        mcp["mcpServers"].pop("kenn-forge")
        local_env.json_write(path, mcp, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, None)
        self.assertEqual(json.loads(path.read_text())["mcpServers"]["kenn-forge"]["url"],
                         "http://127.0.0.1:19092/mcp")

    def test_setup_rejects_a_forge_binary_together_with_without_dev_tools(self):
        with self.assertRaisesRegex(RuntimeError, "without-dev-tools"):
            local_env.setup(self.corpus, self.binary, without_dev_tools=True)

    def test_setup_without_forge_binary_refuses_a_drifted_environment_with_service_markers(self):
        """The 2026-12 drift: no saved binary, Forge unit installed, Pi's Kata and Forge tools gone."""
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        path = self.state / "environment.json"
        drifted = {key: value for key, value in json.loads(path.read_text()).items() if key != "forge_binary"}
        local_env.json_write(path, drifted, replace=True)
        local_env.json_write(self.state / "forge-service.json", {"unit": "engineer-forge.service"}, replace=True)
        before = (self.state / "pi/mcp.json").read_bytes()
        with self.assertRaisesRegex(RuntimeError, "--forge-binary PATH"):
            local_env.setup(self.corpus, None)
        self.assertEqual((self.state / "pi/mcp.json").read_bytes(), before)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
            local_env.setup(self.corpus, None)
        self.assertIn("forge_binary", json.loads(path.read_text()))

    def test_explicit_removal_with_service_markers_is_not_drift_and_is_undone_by_a_forge_binary(self):
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        home = self.root / "accept-home"
        for name in ("forge-service.json", "kata-service.json", "roborev-service.json"):
            local_env.json_write(self.state / name, {"unit": name}, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, None, without_dev_tools=True)
            local_env.setup(self.corpus, None)
        self.assertNotIn("forge_binary", json.loads((self.state / "environment.json").read_text()))
        self.assertEqual(set(json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]), {"the-librarian"})
        self.assertEqual(local_env.dev_tool_markers(), [])
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertFalse((self.state / local_env.DEV_TOOLS_REMOVED_MARKER).exists())
        self.assertEqual(set(json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]),
                         {"the-librarian", "kata", "kenn-forge"})

    def test_setup_without_forge_binary_fails_when_the_saved_binary_is_gone(self):
        self.binary.unlink()
        with self.assertRaisesRegex(RuntimeError, "saved Forge binary"):
            local_env.setup(self.corpus, None)

    def test_setup_refuses_an_environment_without_the_engineer_unit_prefix(self):
        path = self.state / "environment.json"
        legacy = json.loads(path.read_text())
        legacy.pop("unit_prefix")
        local_env.json_write(path, legacy, replace=True)
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "unit_prefix None"):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(path.read_bytes(), before)

    def test_setup_names_new_installs_engineer(self):
        self.assertIn('"tmux", "-L", "engineer-local"', (self.state / "forge/config.toml").read_text())

    def test_setup_still_rejects_a_conflicting_requested_corpus(self):
        other = self.root / "other corpus"
        shutil.copytree(self.corpus, other)
        with self.assertRaisesRegex(RuntimeError, "differs from saved"):
            with contextlib.redirect_stdout(io.StringIO()):
                local_env.setup(other, self.binary)

    def test_setup_rejects_conflicting_saved_mcp_binding_without_mutation(self):
        path = self.state / "pi/mcp.json"
        config = json.loads(path.read_text())
        config["mcpServers"]["the-librarian"]["command"] = "/different/provider"
        local_env.json_write(path, config, replace=True)
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "Librarian binding differs"):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(path.read_bytes(), before)

    def test_setup_preserves_edited_settings(self):
        path = self.state / "pi/settings.json"
        content = '{"theme":"light","custom":"retained"}\n'
        local_env.private_write(path, content, replace=True)
        forge = self.state / "forge/config.toml"
        edited = forge.read_text() + "\n# user setting retained\n"
        local_env.private_write(forge, edited, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(path.read_text(), content)
        self.assertEqual(forge.read_text(), edited)

    def test_setup_rejects_unintentional_path_change(self):
        other = self.root / "other-forge"
        other.touch()
        with self.assertRaisesRegex(RuntimeError, "differs"):
            local_env.setup(self.corpus, other)

    def test_setup_migrates_only_stale_saved_pi_version(self):
        path = self.state / "environment.json"
        saved = json.loads(path.read_text())
        local_env.private_write(path, json.dumps(dict(saved, pi_version="1.0.3")), replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(json.loads(path.read_text()), saved)

    def test_setup_rejects_stale_pi_version_with_other_differences(self):
        path = self.state / "environment.json"
        stale = dict(json.loads(path.read_text()), pi_version="1.0.3",
                     pi_executable="/old/pi")
        local_env.private_write(path, json.dumps(stale), replace=True)
        with self.assertRaisesRegex(RuntimeError, "differs"):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(json.loads(path.read_text()), stale)

    def test_setup_does_not_migrate_version_when_pi_check_fails(self):
        path = self.state / "environment.json"
        stale = dict(json.loads(path.read_text()), pi_version="1.0.3")
        local_env.private_write(path, json.dumps(stale), replace=True)
        with patch.object(env_core, "verify_pi", side_effect=RuntimeError("expected Pi")), \
                self.assertRaisesRegex(RuntimeError, "expected Pi"):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(json.loads(path.read_text()), stale)

    def test_profile_is_private_and_uses_existing_corpus(self):
        for path in (self.state, self.state / "secrets", self.state / "pi"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        mcp = json.loads((self.state / "pi/mcp.json").read_text())
        server = mcp["mcpServers"]["the-librarian"]
        self.assertIn(str(self.corpus), server["args"])
        self.assertEqual(server["exposure"], "codemode")
        self.assertEqual(mcp["mcpServers"]["kata"]["exposure"], "direct")
        self.assertNotIn("cwd", mcp["mcpServers"]["kata"])
        self.assertEqual(mcp["mcpServers"]["kenn-forge"]["url"], "http://127.0.0.1:18092/mcp")
        self.assertEqual(mcp["mcpServers"]["kenn-forge"]["exposure"], "direct")
        # A linked worktree's RUNTIME_ROOT is the main checkout, so install from this checkout.
        with patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        extension = self.state / "pi/extensions/forge-workspace"
        self.assertTrue((extension / "index.ts").is_file())
        self.assertEqual(extension.stat().st_mode & 0o777, 0o700)
        self.assertEqual((extension / "index.ts").stat().st_mode & 0o777, 0o600)
        self.assertIn("[mcp]\nenabled = true", (self.state / "forge/config.toml").read_text())
        self.assertEqual((self.state / "pi/mcp.json").stat().st_mode & 0o777, 0o600)

    def test_forge_extension_directory_replaces_stale_and_edited_files(self):
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        extensions = self.state / "pi/extensions"
        local_env.install_forge_extension()
        stale = extensions / "forge-workspace/stale.ts"
        local_env.private_write(stale, "export {};\n")
        index = extensions / "forge-workspace/index.ts"
        index.write_text("// edited\n")
        local_env.install_forge_extension()
        self.assertFalse(stale.exists())
        source = local_env.RUNTIME_ROOT / "scripts/pi-extensions/forge-workspace"
        self.assertEqual(index.read_text(), (source / "index.ts").read_text())
        self.assertEqual(sorted(path.name for path in (extensions / "forge-workspace").iterdir()),
                         sorted(path.name for path in source.glob("*.ts")))
        self.assertNotIn("forge-workspace.test.mjs", [path.name for path in (extensions / "forge-workspace").iterdir()])

    def test_refinement_profile_loads_intake_contract_not_coder_context(self):
        self.provider()
        self.key()
        _, agents = self.forge_agents()
        profile = agents[local_env.JIRA_REFINEMENT_TARGET]
        bucket = self.state / "private-bucket"
        bucket.mkdir()
        (self.state / "forge/jira-collector-bucket").symlink_to(bucket, target_is_directory=True)
        with patch.dict(os.environ, profile["env"]):
            cmd, env = local_env.pi_launch(profile["command"][1:])
        self.assertEqual(cmd[1:5], ["--provider", "usai", "--model", "gemini-4-carbon"])
        self.assertIn("--no-context-files", cmd)
        self.assertIn("--no-extensions", cmd)
        self.assertEqual(Path(cmd[cmd.index("--append-system-prompt") + 1]).name, "jira-intake.md")
        self.assertEqual(Path(env["JIRA_COLLECTOR_BUCKET"]), bucket.resolve())

    def test_setup_installs_tracked_coder_contract(self):
        installed = self.state / "pi/AGENTS.md"
        self.assertEqual(installed.read_text(), local_env.CODER_CONTRACT.read_text())
        self.assertEqual(installed.stat().st_mode & 0o777, 0o600)
        installed.write_text("stale\n")
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(installed.read_text(), local_env.CODER_CONTRACT.read_text())

    def test_pi_extension_installation_is_private_pinned_and_preserves_settings(self):
        path = self.state / "pi/settings.json"
        config = json.loads(path.read_text())
        config["theme"] = "retained"
        config["packages"] = [*config.get("packages", []), "npm:pi-subagents@0.0.1"]
        config.pop("subagents", None)
        local_env.json_write(path, config, replace=True)
        before = config.copy()

        installed = []

        kata_installs = []
        kata_envs = []

        def install(command, **kwargs):
            if command[1:2] == ["agent-hook"]:
                kata_installs.append(command)
                kata_envs.append(kwargs["env"])
                self.assertTrue(kwargs["check"])
                return
            self.assertEqual(command[:2], ["/usr/bin/pi", "install"])
            self.assertIn(command[2], local_env.PI_EXTENSIONS)
            installed.append(command[2])
            self.assertEqual(kwargs["cwd"], self.state / "home")
            self.assertEqual(kwargs["env"]["PI_CODING_AGENT_DIR"], str(self.state / "pi"))
            self.assertNotIn("USAI_API_KEY", kwargs["env"])
            self.assertTrue(kwargs["check"])
            current = json.loads(path.read_text())
            current["packages"] = list(dict.fromkeys([*current["packages"], command[2]]))
            local_env.json_write(path, current, replace=True)

        with patch.object(subprocess, "run", side_effect=install) as run:
            with contextlib.redirect_stdout(io.StringIO()):
                local_env.install_pi_extensions()
                local_env.install_pi_extensions()
        saved = json.loads(path.read_text())
        self.assertEqual(run.call_count, 2 * (len(local_env.PI_EXTENSIONS) + 2))
        self.assertEqual(installed, list(local_env.PI_EXTENSIONS) * 2)
        kata = str(local_env.RUNTIME_ROOT / "kata/kata")
        self.assertEqual(kata_installs, [
            [kata, "agent-hook", "install", "pi", "--executable", kata],
            [kata, "agent-hook", "uninstall", "pi", "--contract-only"],
        ] * 2)
        self.assertEqual(kata_envs[0]["PI_CODING_AGENT_DIR"], str(self.state / "pi"))
        self.assertEqual(saved["theme"], before["theme"])
        self.assertIn(str(local_env.RUNTIME_ROOT / "superpowers"), saved["packages"])
        self.assertNotIn("npm:pi-subagents@0.0.1", saved["packages"])
        for extension in local_env.PI_EXTENSIONS:
            self.assertEqual(saved["packages"].count(extension), 1)
        self.assertEqual(saved["subagents"]["defaultProvider"], "usai")
        self.assertEqual(saved["subagents"]["defaultModel"], "inherit")
        self.assertEqual(saved["subagents"]["toolActivation"], "eager")
        self.assertEqual(saved["subagents"]["modelScope"]["allow"], ["inherit", "usai/*"])
        for name in ("delegate", "oracle", "reviewer", "scout", "worker"):
            self.assertEqual(saved["subagents"]["agentOverrides"][name]["model"], "inherit")
            self.assertTrue(saved["subagents"]["agentOverrides"][name]["advertise"])
        for disabled_name in local_env.PI_DISABLED_BUILTIN_SUBAGENTS:
            self.assertTrue(saved["subagents"]["agentOverrides"][disabled_name]["disabled"])
            self.assertFalse(saved["subagents"]["agentOverrides"][disabled_name]["advertise"])
        self.assertEqual(list(self.global_pi.iterdir()), [])

    def test_review_extension_installation_reports_failure_and_wrong_profile(self):
        with patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(
                1, ["pi", "install"])):
            with self.assertRaises(subprocess.CalledProcessError):
                local_env.install_pi_extensions()
        with patch.object(subprocess, "run"):
            with self.assertRaisesRegex(RuntimeError, "isolated profile"):
                local_env.install_pi_extensions()

    def test_provider_updates_preserve_unrelated_configuration(self):
        path = self.state / "pi/models.json"
        local_env.json_write(path, {"providers": {"local": {"models": [{"id": "keep"}]}}})
        self.provider()
        self.assertIn("local", json.loads(path.read_text())["providers"])

    def test_provider_rejects_embedded_credentials_and_plaintext(self):
        for url in ("http://usai.example.test/v1", "https://token@usai.example.test/v1",
                    "https://usai.example.test/v1?key=test"):
            with self.subTest(url=url), self.assertRaisesRegex(RuntimeError, "HTTPS without credentials"):
                local_env.configure_provider(url, "model", "openai-completions")

    def test_configure_provider_sets_capped_context_limits_for_known_models(self):
        local_env.configure_provider(
            "https://usai.example.test/v1",
            "claude-opus-5.5",
            "openai-completions",
        )
        entries = {
            entry["id"]: entry
            for entry in json.loads((self.state / "pi/models.json").read_text())["providers"]["usai"]["models"]
        }
        for model_id in ("claude-opus-5.5", "claude-opus-5", "claude-sonnet-5.5", "claude-sonnet-5.6",
                         "claude-haiku-5.5"):
            self.assertEqual(entries[model_id]["contextWindow"], 400_000)
            self.assertEqual(entries[model_id]["maxTokens"], 32_000)
        for model_id in ("gemini-4-argon", "gemini-4-carbon", "gemini-4-neon", "gemini-helium",
                         "claude_4_5_sonnet"):
            self.assertEqual(entries[model_id]["contextWindow"], 200_000)
            self.assertEqual(entries[model_id]["maxTokens"], 32_000)
        for model_id in ("gpt-6.1-sol-latest-guardrails-defaultv2",
                         "gpt-5.6-sol-latest-guardrails-defaultv2"):
            self.assertEqual(entries[model_id]["contextWindow"], 272_000)
            self.assertEqual(entries[model_id]["maxTokens"], 32_000)
        self.assertNotIn("contextWindow", entries["llama_4_maverick"])
        self.assertNotIn("maxTokens", entries["llama_4_maverick"])

    def test_every_chat_model_but_the_known_gaps_has_a_context_window(self):
        # A new model without a window silently gets Pi's 128k default; fail when one is added.
        gaps = set(usai.models_without_context_window(usai.USAI_CHAT_MODELS, {}))
        self.assertLessEqual(gaps, {"llama_4_maverick"})

    def test_configure_provider_warns_about_models_without_a_context_window(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            local_env.configure_provider("https://usai.example.test/v1", "claude-opus-5.5", "openai-completions")
        self.assertRegex(out.getvalue(), r"WARN no context window .*llama_4_maverick")
        self.assertNotIn("gemini-4-carbon", out.getvalue().split("WARN no context window")[1])

    def test_output_only_advertised_limit_reaches_pi_models_forge_env_and_copilot(self):
        self.save_catalog({"llama_4_maverick": {"maxTokens": 4_000}})
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_provider("https://usai.example.test/v1", "llama_4_maverick", "openai-completions")
        entries = {entry["id"]: entry for entry in
                   json.loads((self.state / "pi/models.json").read_text())["providers"]["usai"]["models"]}
        self.assertEqual(entries["llama_4_maverick"]["maxTokens"], 4_000)
        self.assertNotIn("contextWindow", entries["llama_4_maverick"])
        _, agents = self.forge_agents()
        self.assertEqual(agents["pi-sonnet"]["env"]["ENGINEER_MODEL_MAX_TOKENS"], "4000")
        self.assertNotIn("ENGINEER_MODEL_CONTEXT_WINDOW", agents["pi-sonnet"]["env"])
        # Launching with that generated Forge environment succeeds and keeps the output cap.
        self.key()
        with patch.dict(os.environ, agents["pi-sonnet"]["env"]):
            local_env.pi_launch(["--no-session"])
        entries = {entry["id"]: entry for entry in
                   json.loads((self.state / "pi/models.json").read_text())["providers"]["usai"]["models"]}
        self.assertEqual(entries["llama_4_maverick"]["maxTokens"], 4_000)
        self.assertNotIn("contextWindow", entries["llama_4_maverick"])

    def test_configure_provider_applies_advertised_limits_to_uncapped_models(self):
        self.save_catalog({"llama_4_maverick": {"contextWindow": 131_072, "maxTokens": 8_000},
                           "gemini-4-argon": {"contextWindow": 150_000}})
        self.provider()
        entries = {entry["id"]: entry for entry in
                   json.loads((self.state / "pi/models.json").read_text())["providers"]["usai"]["models"]}
        self.assertEqual((entries["llama_4_maverick"]["contextWindow"], entries["llama_4_maverick"]["maxTokens"]),
                         (131_072, 8_000))
        self.assertEqual(entries["gemini-4-argon"]["contextWindow"], 150_000)

    def forge_agents(self):
        config = tomllib.loads((self.state / "forge/config.toml").read_text())
        return config, {agent["key"]: agent for agent in config["agents"]}

    def test_fresh_forge_config_defines_sonnet_argon_and_disables_every_builtin(self):
        _, agents = self.forge_agents()
        wrapper = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        self.assertEqual(agents["pi-sonnet"]["command"], [wrapper])
        self.assertEqual(agents["pi-argon"]["command"], [wrapper, "--model", "gemini-4-argon"])
        for key in ("pi", "claude", "codex", "gemini", "opencode", "aider"):
            self.assertEqual(agents[key], {"key": key, "enabled": False})
        self.assertEqual(agents["pi-sonnet"]["env"], {
            "KENN_FORGE_TARGET_KEY": "pi-sonnet", "ENGINEER_MODEL": "claude-sonnet-5.6",
            "ENGINEER_MODEL_CONTEXT_WINDOW": "400000", "ENGINEER_MODEL_MAX_TOKENS": "32000"})
        self.assertEqual(agents["pi-argon"]["env"], {
            "KENN_FORGE_TARGET_KEY": "pi-argon", "ENGINEER_MODEL": "gemini-4-argon",
            "ENGINEER_MODEL_CONTEXT_WINDOW": "200000", "ENGINEER_MODEL_MAX_TOKENS": "32000"})
        self.assertNotIn("Pi (USAi)", (self.state / "forge/config.toml").read_text())

    def test_legacy_forge_config_migrates_in_place_keeping_user_tables(self):
        wrapper = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        forge = self.state / "forge/config.toml"
        legacy = (
            'host = "127.0.0.1"\nport = 18091\n'
            "# user comment\n"
            '[[repos]]\nowner = "gsa"\nname = "the_engineer"\npath = "/x"\n'
            '[[agents]]\nkey = "pi"\nlabel = "Pi (USAi)"\nenabled = true\n'
            f'command = ["{wrapper}"]\n'
            '[agents.env]\nCUSTOM = "kept"\nENGINEER_MODEL_CONTEXT_WINDOW = "1"\n'
            '[[agents]]\nkey = "pi-argon"\nlabel = "Pi (Gemini 4 Argon)"\nenabled = true\n'
            f'command = ["{wrapper}", "--model", "gemini-4-argon"]\n'
            '[[agents]]\nkey = "claude"\nenabled = false\n'
            '[[kata_projects]]\nrepo = "gsa/the_engineer"\nproject = "the_engineer"\n'
            '[activity]\nenabled = true\n'
        )
        local_env.private_write(forge, legacy, replace=True)
        before = tomllib.loads(legacy)
        local_env.migrate_forge_agents(forge, Path(wrapper))
        text = forge.read_text()
        config, agents = self.forge_agents()
        self.assertIn("# user comment", text)
        for table in ("repos", "kata_projects", "activity"):
            self.assertEqual(config[table], before[table])
        self.assertEqual(agents["pi-sonnet"]["command"], [wrapper])
        self.assertEqual(agents["pi-sonnet"]["env"]["CUSTOM"], "kept")
        self.assertEqual(agents["pi-sonnet"]["env"]["ENGINEER_MODEL_CONTEXT_WINDOW"], "400000")
        self.assertEqual(agents["pi-argon"]["env"]["ENGINEER_MODEL_CONTEXT_WINDOW"], "200000")
        self.assertEqual(agents["pi"], {"key": "pi", "enabled": False})
        for key in ("codex", "gemini", "opencode", "aider"):
            self.assertEqual(agents[key], {"key": key, "enabled": False})
        self.assertEqual(len(config["agents"]), len({agent["key"] for agent in config["agents"]}))
        self.assertNotIn("Pi (USAi)", text)
        # A second run is a no-op.
        local_env.migrate_forge_agents(forge, Path(wrapper))
        self.assertEqual(forge.read_text(), text)

    def test_setup_runs_the_forge_agent_migration_on_an_existing_config(self):
        wrapper = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        forge = self.state / "forge/config.toml"
        local_env.private_write(forge, (
            '[[repos]]\nowner = "gsa"\nname = "r"\n'
            f'[[agents]]\nkey = "pi"\nlabel = "Pi (USAi)"\ncommand = ["{wrapper}"]\n'), replace=True)
        with patch.object(env_core, "ROOT", local_env.RUNTIME_ROOT), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        config, agents = self.forge_agents()
        self.assertEqual(config["repos"], [{"owner": "gsa", "name": "r"}])
        self.assertEqual(agents["pi"], {"key": "pi", "enabled": False})
        self.assertIn("pi-argon", agents)

    def test_migration_keeps_an_existing_sonnet_and_disables_the_legacy_launcher(self):
        wrapper = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        forge = self.state / "forge/config.toml"
        local_env.private_write(forge, (
            f'[[agents]]\nkey = "pi"\nlabel = "Pi (USAi)"\ncommand = ["{wrapper}"]\n'
            f'[[agents]]\nkey = "pi-sonnet"\nlabel = "Mine"\ncommand = ["{wrapper}"]\n'), replace=True)
        local_env.migrate_forge_agents(forge, Path(wrapper))
        _, agents = self.forge_agents()
        self.assertEqual(agents["pi"], {"key": "pi", "enabled": False})
        self.assertEqual(agents["pi-sonnet"]["label"], "Mine")

    def test_migration_renames_the_jira_profile_and_updates_its_model(self):
        wrapper = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        forge = self.state / "forge/config.toml"
        local_env.private_write(forge, (
            '[[agents]]\nkey = "pi-jira-intake"\nlabel = "Pi (Jira intake)"\nenabled = true\n'
            f'command = ["{wrapper}", "--model", "gemini-4-neon"]\n'
            '[agents.env]\nENGINEER_MODEL = "gemini-4-neon"\nKENN_FORGE_TARGET_KEY = "pi-jira-intake"\n'
        ), replace=True)
        local_env.migrate_forge_agents(forge, Path(wrapper))
        _, agents = self.forge_agents()
        self.assertNotIn("pi-jira-intake", agents)
        self.assertEqual(agents["pi-jira-refinement"], {
            "key": "pi-jira-refinement", "label": "Pi (Jira refinement)", "enabled": True,
            "command": [wrapper, "--model", "gemini-4-carbon"],
            "env": {
                "KENN_FORGE_TARGET_KEY": "pi-jira-refinement",
                "ENGINEER_MODEL": "gemini-4-carbon",
                "ENGINEER_MODEL_CONTEXT_WINDOW": "200000",
                "ENGINEER_MODEL_MAX_TOKENS": "32000",
            },
        })

    def test_migration_keeps_a_disabled_jira_profile_disabled(self):
        wrapper = str(local_env.RUNTIME_ROOT / "scripts/pi-local.py")
        forge = self.state / "forge/config.toml"
        local_env.private_write(forge, (
            '[[agents]]\nkey = "pi-jira-intake"\nlabel = "Mine"\nenabled = false\n'
            f'command = ["{wrapper}"]\n'), replace=True)
        local_env.migrate_forge_agents(forge, Path(wrapper))
        _, agents = self.forge_agents()
        self.assertNotIn("pi-jira-intake", agents)
        self.assertEqual(agents["pi-jira-refinement"]["label"], "Mine")
        self.assertIs(agents["pi-jira-refinement"]["enabled"], False)

    def test_migration_leaves_a_user_owned_pi_agent_alone(self):
        forge = self.state / "forge/config.toml"
        local_env.private_write(forge, '[[agents]]\nkey = "pi"\nlabel = "My Pi"\ncommand = ["pi"]\n', replace=True)
        local_env.migrate_forge_agents(forge, Path("/w/scripts/pi-local.py"))
        _, agents = self.forge_agents()
        self.assertEqual(agents["pi"]["command"], ["pi"])
        self.assertEqual(agents["pi"]["label"], "My Pi")

    def test_configure_provider_syncs_forge_env_with_the_saved_catalog(self):
        self.save_catalog({"claude-sonnet-5.5": {"contextWindow": 300_000, "maxTokens": 16_000}})
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_provider("https://usai.example.test/v1", "claude-sonnet-5.5", "openai-completions")
        _, agents = self.forge_agents()
        self.assertEqual(agents["pi-sonnet"]["env"]["ENGINEER_MODEL"], "claude-sonnet-5.5")
        self.assertEqual(agents["pi-sonnet"]["env"]["ENGINEER_MODEL_CONTEXT_WINDOW"], "300000")
        self.assertEqual(agents["pi-sonnet"]["env"]["ENGINEER_MODEL_MAX_TOKENS"], "16000")
        # A coder model with no known limits records the model but no stale limits.
        self.provider()
        _, agents = self.forge_agents()
        self.assertEqual(agents["pi-sonnet"]["env"]["ENGINEER_MODEL"], "demo-model")
        self.assertNotIn("ENGINEER_MODEL_CONTEXT_WINDOW", agents["pi-sonnet"]["env"])

    def test_configure_provider_rejects_same_family_or_invalid_review_models(self):
        for coder, reviewer in (
            ("claude-opus-5.5", "claude-sonnet-5.5"),
            ("gpt-6.1-sol-latest-guardrails-defaultv2", "gpt-5.6-sol-latest-guardrails-defaultv2"),
            ("gemini-4-argon", "gemini-3.8-flash"),
            ("claude-opus-5.5", "llama_4_maverick"),
            ("claude-opus-5.5", "cohere_english_v3"),
        ):
            with self.subTest(coder=coder, reviewer=reviewer), self.assertRaises(RuntimeError):
                local_env.configure_provider(
                    "https://usai.example.test/v1",
                    coder,
                    "openai-completions",
                    review_model=reviewer,
                )
        local_env.configure_provider(
            "https://usai.example.test/v1",
            "claude-opus-5.5",
            "openai-completions",
            review_model="gpt-6.1-sol-latest-guardrails-defaultv2",
        )
        local_env.sync_roborev_review_model("gpt-5.6-sol-latest-guardrails-defaultv2")
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            local_env.validate_roborev_config()


if __name__ == "__main__":
    unittest.main()

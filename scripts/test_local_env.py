import contextlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.parse

import local_env
import local_state
import test_support


class RuntimeRootTests(unittest.TestCase):
    def test_normal_checkout_uses_source_root(self):
        source = Path("/checkout")
        with patch.object(local_env.subprocess, "run", return_value=MagicMock(
                returncode=0, stdout=".git\n")):
            self.assertEqual(local_env.resolve_runtime_root(source, {}), source)

    def test_linked_worktree_uses_git_common_checkout(self):
        source = Path("/checkout/.local/environment/forge/worktrees/repo/task")
        common = Path("/checkout/.git")
        with patch.object(local_env.subprocess, "run", return_value=MagicMock(
                returncode=0, stdout=str(common) + "\n")):
            self.assertEqual(local_env.resolve_runtime_root(source, {}), Path("/checkout"))

    def test_explicit_runtime_root_must_be_absolute_and_existing(self):
        with self.assertRaisesRegex(RuntimeError, "absolute"):
            local_env.resolve_runtime_root(Path("/checkout"),
                                           {"ENGINEER_RUNTIME_ROOT": "relative"})
        with self.assertRaisesRegex(RuntimeError, "existing directory"):
            local_env.resolve_runtime_root(
                Path("/checkout"), {"ENGINEER_RUNTIME_ROOT": "/missing/runtime/root"})

    def test_explicit_runtime_root_wins_without_git_lookup(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(local_env.subprocess, "run") as run:
            root = Path(directory)
            self.assertEqual(local_env.resolve_runtime_root(
                Path("/worktree"), {"ENGINEER_RUNTIME_ROOT": str(root)}), root)
        run.assert_not_called()


class PiVersionTests(unittest.TestCase):
    def test_approved_runtime_is_accepted(self):
        config = {"pi_executable": "/test/pi"}
        with patch.object(local_env.subprocess, "run",
                          return_value=MagicMock(stdout=local_env.PI_VERSION + "\n")):
            self.assertEqual(local_env.verify_pi(config, env={}), "/test/pi")

    def test_other_versions_are_rejected(self):
        for version in ("1.0.3", f"{local_env.PI_VERSION}.1", ""):
            with self.subTest(version=version), \
                    patch.object(local_env.subprocess, "run",
                                 return_value=MagicMock(stdout=version)), \
                    self.assertRaisesRegex(
                        RuntimeError, f"expected Pi {re.escape(local_env.PI_VERSION)};"):
                local_env.verify_pi({"pi_executable": "/test/pi"}, env={})


class NetworkEnvironmentTests(unittest.TestCase):
    """CA bundle and proxy pass-through for TLS-inspecting corporate proxies (synthetic paths only)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bundle = self.root / "system-bundle.crt"
        self.bundle.write_text("synthetic bundle\n")

    def network(self, source, bundle=None):
        with patch.object(local_env.host_setup_module(), "SYSTEM_CA_BUNDLE", self.bundle if bundle is None else bundle):
            return local_env.network_environment(source)

    def test_defaults_to_system_bundle_when_unset(self):
        env = self.network({})
        for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "PIP_CERT", "NODE_EXTRA_CA_CERTS"):
            self.assertEqual(env[name], str(self.bundle))
        self.assertNotIn("CURL_CA_BUNDLE", env)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("NO_PROXY", env)

    def test_missing_bundle_sets_nothing(self):
        self.assertEqual(self.network({}, bundle=self.root / "absent.crt"), {})

    def test_caller_values_win_and_seed_the_other_defaults(self):
        custom = "/synthetic/corporate.pem"
        env = self.network({"SSL_CERT_FILE": custom, "PIP_CERT": "/synthetic/pip.pem",
                            "SSL_CERT_DIR": "/synthetic/certs", "AWS_CA_BUNDLE": custom,
                            "CURL_CA_BUNDLE": custom})
        self.assertEqual(env["SSL_CERT_FILE"], custom)
        self.assertEqual(env["PIP_CERT"], "/synthetic/pip.pem")
        self.assertEqual(env["REQUESTS_CA_BUNDLE"], custom)
        self.assertEqual(env["NODE_EXTRA_CA_CERTS"], custom)
        self.assertEqual(env["SSL_CERT_DIR"], "/synthetic/certs")
        self.assertEqual(env["AWS_CA_BUNDLE"], custom)
        self.assertEqual(env["CURL_CA_BUNDLE"], custom)

    def test_proxy_variables_pass_through_with_loopback_exempt(self):
        env = self.network({"HTTPS_PROXY": "http://proxy.invalid:3128", "http_proxy": "http://proxy.invalid:3128",
                            "NO_PROXY": ".example.invalid", "UNRELATED": "x"})
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy.invalid:3128")
        self.assertEqual(env["http_proxy"], "http://proxy.invalid:3128")
        self.assertEqual(env["NO_PROXY"], ".example.invalid,127.0.0.1,localhost,::1")
        self.assertEqual(env["no_proxy"], ".example.invalid,127.0.0.1,localhost,::1")
        self.assertNotIn("UNRELATED", env)

    def test_no_proxy_cases_stay_consistent(self):
        both = self.network({"HTTPS_PROXY": "http://proxy.invalid:3128",
                             "NO_PROXY": ".upper.invalid", "no_proxy": ".lower.invalid"})
        self.assertEqual(both["NO_PROXY"], ".upper.invalid,127.0.0.1,localhost,::1")
        self.assertEqual(both["no_proxy"], ".lower.invalid,127.0.0.1,localhost,::1")
        wildcard = self.network({"HTTPS_PROXY": "http://proxy.invalid:3128", "no_proxy": "*"})
        self.assertEqual(wildcard["NO_PROXY"], "*")
        self.assertEqual(wildcard["no_proxy"], "*")

    def test_base_environment_exposes_the_pinned_ruff(self):
        env = local_env.base_environment(roborev_executable=self.root / "bin/roborev")
        self.assertIn(str(local_env.RUFF_BINARY.parent), env["PATH"].split(os.pathsep))
        self.assertEqual(local_env.RUFF_BINARY.name, "ruff")
        self.assertIn(f"ruff-{local_env.RUFF_VERSION}", str(local_env.RUFF_BINARY))

    def test_ruff_gate_opt_out_reaches_pi(self):
        with patch.dict(os.environ, {"ENGINEER_DISABLE_RUFF_GATE": "1"}):
            env = local_env.base_environment(roborev_executable=self.root / "bin/roborev")
        self.assertEqual(env["ENGINEER_DISABLE_RUFF_GATE"], "1")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ENGINEER_DISABLE_RUFF_GATE", None)
            env = local_env.base_environment(roborev_executable=self.root / "bin/roborev")
        self.assertNotIn("ENGINEER_DISABLE_RUFF_GATE", env)

    def test_only_ca_node_options_pass_through(self):
        env = self.network({"NODE_OPTIONS": "--max-old-space-size=64 --use-openssl-ca --inspect"})
        self.assertEqual(env["NODE_OPTIONS"], "--use-openssl-ca")
        self.assertNotIn("NODE_OPTIONS", self.network({"NODE_OPTIONS": "--inspect"}))

    def test_base_environment_exposes_rtk_with_private_state_and_no_telemetry(self):
        state = self.root / "state"
        with patch.object(local_env, "STATE", state):
            env = local_env.base_environment(roborev_executable=self.root / "bin/roborev")
        self.assertEqual(local_env.RTK_VERSION, local_env.toolchain_pins()["RTK_VERSION"])
        self.assertIn(str(local_env.RTK_BINARY.parent), env["PATH"].split(os.pathsep))
        self.assertEqual(local_env.RTK_BINARY.name, "rtk")
        self.assertIn(f"rtk-{local_env.RTK_VERSION}", str(local_env.RTK_BINARY))
        self.assertEqual(env["RTK_TELEMETRY_DISABLED"], "1")
        self.assertEqual(env["RTK_DB_PATH"], str(state / "rtk/history.db"))
        self.assertEqual(Path(env["RTK_DB_PATH"]).parent.parent, state)

    def test_rtk_opt_out_reaches_the_pi_environment_only_when_set(self):
        state = self.root / "state"
        executable = self.root / "bin/roborev"
        with patch.object(local_env, "STATE", state):
            with patch.dict(os.environ, {"ENGINEER_DISABLE_RTK": "1"}):
                self.assertEqual(local_env.base_environment(executable)["ENGINEER_DISABLE_RTK"], "1")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ENGINEER_DISABLE_RTK", None)
                self.assertNotIn("ENGINEER_DISABLE_RTK", local_env.base_environment(executable))

    def test_base_and_kata_environments_carry_the_network_variables(self):
        state = self.root / "state"
        isolated_env = {
            key: value for key, value in os.environ.items()
            if key not in local_env.CA_BUNDLE_VARIABLES + local_env.PROXY_VARIABLES
            and key != "NODE_OPTIONS"
        }
        isolated_env["HTTPS_PROXY"] = "http://proxy.invalid:3128"
        with patch.object(local_env, "STATE", state), \
                patch.object(local_env.host_setup_module(), "SYSTEM_CA_BUNDLE", self.bundle), \
                patch.dict(os.environ, isolated_env, clear=True):
            base = local_env.base_environment(roborev_executable=self.root / "bin/roborev")
            kata = local_env.kata_environment()
        for env in (base, kata):
            self.assertEqual(env["SSL_CERT_FILE"], str(self.bundle))
            self.assertEqual(env["HTTPS_PROXY"], "http://proxy.invalid:3128")


class PortOffsetTests(unittest.TestCase):
    def test_valid_offsets_are_accepted(self):
        for value, expected in (("0", 0), (" 1000 ", 1000), (1000, 1000), (20000, 20000)):
            with self.subTest(value=value):
                self.assertEqual(local_env.parse_port_offset(value), expected)

    def test_invalid_or_colliding_offsets_are_rejected(self):
        # 1 maps roborev 17373 onto 17374; 11 maps AgentsView 18080 onto Forge 18091.
        for value in ("-1", "abc", "1.5", True, -5, "1", "11", "48000"):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                local_env.parse_port_offset(value)

    def test_environment_overrides_saved_offset_and_missing_settings_default_to_zero(self):
        with tempfile.TemporaryDirectory(dir=local_state.state_parent()) as directory:
            path = Path(directory) / "environment.json"
            self.assertEqual(local_env.resolve_port_offset({}, path), 0)
            path.write_text('{"port_offset": 2000}')
            self.assertEqual(local_env.resolve_port_offset({}, path), 2000)
            self.assertEqual(local_env.resolve_port_offset({"ENGINEER_PORT_OFFSET": "1000"}, path), 1000)
            self.assertEqual(local_env.resolve_port_offset({"ENGINEER_PORT_OFFSET": ""}, path), 2000)


class SingleHomeTests(unittest.TestCase):
    """Each service, port, model, MCP and key name has one home in local_env (the_engineer#bf8d)."""

    def test_service_table_orders_units_ports_and_pages_in_one_place(self):
        self.assertEqual(tuple(local_env.SERVICES), ("kata", "agentsview", "roborev", "forge"))
        self.assertEqual(local_env.UNITS, {name: f"engineer-{name}.service" for name in local_env.SERVICES})
        self.assertEqual(local_env.SERVICE_PORTS["roborev"], (local_env.ROBOREV_PORT, local_env.ROBOREV_WEB_PORT))
        self.assertEqual(
            [(key, name) for key, name, _ in local_env.dashboard_links()],
            [("forge", "Forge"), ("kata", "Kata"), ("roborev", "roborev"), ("agentsview", "AgentsView")])
        self.assertEqual(local_env.dashboard_links(local_env.BASIC_SERVICES),
                         [("agentsview", "AgentsView", f"http://127.0.0.1:{local_env.AGENTSVIEW_PORT}/")])

    def test_pi_and_copilot_share_each_dev_tool_mcp_server(self):
        servers = local_env.dev_tool_mcp_servers({"kata": {"exposure": "direct"}, "kenn-forge": {"tools": ["*"]}})
        self.assertEqual(tuple(servers), local_env.DEV_TOOL_MCP_SERVERS)
        self.assertEqual(servers["kata"]["env"], {"KATA_SERVER": local_env.KATA_URL})
        self.assertEqual(servers["kenn-forge"]["url"], f"http://127.0.0.1:{local_env.FORGE_MCP_PORT}/mcp")
        self.assertEqual(servers["kata"]["exposure"], "direct")
        self.assertEqual(servers["kenn-forge"]["tools"], ["*"])

    def test_one_usai_key_path_and_writer(self):
        with tempfile.TemporaryDirectory(dir=local_state.state_parent()) as directory:
            with patch.object(local_env, "STATE", Path(directory) / "environment"):
                local_env.private_dir(local_env.STATE)
                local_env.save_key("test-only-token")
                path = local_env.usai_key_path()
                self.assertEqual(path, local_env.STATE / "secrets/usai-api-key")
                self.assertEqual(path.read_text(), "test-only-token\n")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(local_env.load_usai_key(), "test-only-token")

    def test_default_models_and_url_have_one_home(self):
        self.assertEqual(local_env.USAI_BASE_URL, "https://api.gsa.usai.gov/api/v1")
        with tempfile.TemporaryDirectory(dir=local_state.state_parent()) as directory:
            state = Path(directory) / "environment"
            with patch.object(local_env, "STATE", state):
                local_env.private_dir(state)
                self.assertEqual(local_env.forge_profile_model({"model": None}), local_env.DEFAULT_CODER_MODEL)
                local_env.json_write(state / "usai.json", {"model": "saved-model"})
                self.assertEqual(local_env.forge_profile_model({"model": None}), "saved-model")
        self.assertEqual({profile["model"] for profile in local_env.FORGE_PI_PROFILES} - {None},
                         {local_env.ARGON_MODEL})


class IdentityTests(unittest.TestCase):
    def test_saved_environment_must_record_the_engineer_unit_prefix(self):
        with tempfile.TemporaryDirectory(dir=local_state.state_parent()) as directory:
            path = Path(directory) / "environment.json"
            local_env.check_unit_prefix(path)
            path.write_text('{"unit_prefix": "engineer"}')
            local_env.check_unit_prefix(path)
            for text in ('{"forge_binary": "/x"}', '{"unit_prefix": "kenn-kopy"}'):
                with self.subTest(text=text):
                    path.write_text(text)
                    with self.assertRaisesRegex(RuntimeError, "unit_prefix"):
                        local_env.check_unit_prefix(path)
            path.write_text("{")
            with self.assertRaisesRegex(RuntimeError, "cannot read"):
                local_env.check_unit_prefix(path)

    def test_legacy_environment_names_are_ignored(self):
        with tempfile.TemporaryDirectory(dir=local_state.state_parent()) as directory:
            path = Path(directory) / "environment.json"
            self.assertEqual(local_env.resolve_port_offset({"KENN_KOPY_PORT_OFFSET": "1000"}, path), 0)


class LocalEnvironmentTests(unittest.TestCase):
    def setUp(self):
        private = test_support.private_environment(self, prefix="local-env-test-", home="real-home")
        cwd = Path.cwd()
        self.addCleanup(os.chdir, cwd)
        self.root, self.state, self.home = private.root, private.state, private.home
        self.addCleanup(patch.stopall)
        self.global_pi = self.root / "global-pi"
        self.global_pi.mkdir()
        patch.object(local_env, "GLOBAL_PI", self.global_pi).start()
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
        patch.object(local_env.shutil, "which", return_value="/usr/bin/pi").start()
        patch.object(local_env, "verify_pi", return_value="/usr/bin/pi").start()
        # Forge may be explicitly running on the developer host; tests model the
        # normal stopped state unless a test opts into a probe response.
        patch.object(local_env, "forge_probe", return_value=None).start()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)

    def provider(self):
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_provider("https://usai.example.test/v1", "demo-model", "openai-completions")

    def key(self):
        local_env.private_write(self.state / "secrets/usai-api-key", "test-only-token\n", replace=True)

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

        with patch.object(local_env, "private_write", record), contextlib.redirect_stdout(io.StringIO()):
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
        with patch.object(local_env, "ROOT", local_env.RUNTIME_ROOT), \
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
        with patch.object(local_env, "ROOT", local_env.RUNTIME_ROOT), \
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
    def test_setup_without_corpus_omits_librarian_and_records_no_corpus(self):
        state = self.root / "fresh-environment"
        with patch.object(local_env, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(None, self.binary)
            environment = json.loads((state / "environment.json").read_text())
            servers = json.loads((state / "pi/mcp.json").read_text())["mcpServers"]
            # Rerunning without a corpus is idempotent.
            local_env.setup(None, self.binary)
        self.assertNotIn("corpus", environment)
        self.assertEqual(set(servers), {"kata", "kenn-forge"})

    def test_setup_without_dev_tools_configures_no_forge_or_kata_and_can_add_them_later(self):
        state = self.root / "basic-environment"
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
        with patch.object(local_env, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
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

    def test_setup_removing_dev_tools_keeps_librarian_and_drops_their_pi_settings(self):
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
            self.assertTrue((self.state / "pi/extensions/forge-workspace").is_dir())
            local_env.setup(self.corpus, None, without_dev_tools=True)
        self.assertNotIn("forge_binary", json.loads((self.state / "environment.json").read_text()))
        self.assertEqual(set(json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]),
                         {"the-librarian"})
        self.assertFalse((self.state / "pi/extensions/forge-workspace").exists())

    def test_setup_without_forge_binary_keeps_the_saved_developer_tools(self):
        """A rerun that names no Forge binary (for example to rebind a Librarian) is not a removal."""
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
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
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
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
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
        patch.object(local_env, "FORGE_MCP_PORT", 19092).start()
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
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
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
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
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

    def test_setup_without_corpus_preserves_an_existing_librarian_binding(self):
        before = json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]["the-librarian"]
        saved = (self.state / "environment.json").read_text()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(None, self.binary)
        after = json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]["the-librarian"]
        self.assertEqual(before, after)
        self.assertEqual((self.state / "environment.json").read_text(), saved)

    def test_setup_without_corpus_keeps_an_explicit_librarian_binding(self):
        executable, _, selection = self.explicit_librarian()
        toolkit = executable.parents[2]
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_librarian(toolkit)
            saved = (self.state / "environment.json").read_text()
            local_env.setup(None, self.binary)
        self.assertEqual((self.state / "environment.json").read_text(), saved)

    def test_setup_still_rejects_a_conflicting_requested_corpus(self):
        other = self.root / "other corpus"
        shutil.copytree(self.corpus, other)
        with self.assertRaisesRegex(RuntimeError, "differs from saved"):
            with contextlib.redirect_stdout(io.StringIO()):
                local_env.setup(other, self.binary)

    def test_legacy_librarian_binding_keeps_saved_shape_and_command(self):
        environment = json.loads((self.state / "environment.json").read_text())
        self.assertEqual(environment, {
            "corpus": str(self.corpus),
            "forge_binary": str(self.binary),
            "pi_executable": "/usr/bin/pi",
            "pi_version": local_env.PI_VERSION,
            "unit_prefix": "engineer",
        })
        server = json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]["the-librarian"]
        self.assertEqual(server, {
            "command": str(self.corpus / "tools/context-mcp/.venv/bin/qualified-context-mcp"),
            "args": ["--root", str(self.corpus), "--reader",
                     str(self.corpus / "tools/context-index/context_index.py")],
            "exposure": "codemode",
            "timeout": 60,
        })

    def explicit_librarian(self):
        executable = self.root / "toolkit/.venv/bin/librarian-mcp"
        reader = self.root / "toolkit/tools/context-index/context_index.py"
        selection = self.root / "toolkit/config/selection.local.json"
        for path in (executable, reader, selection):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        return executable, reader, selection

    def test_explicit_librarian_binding_and_selection_are_saved_and_reused(self):
        executable, reader, selection = self.explicit_librarian()
        state = self.root / "explicit-environment"
        toolkit = executable.parents[2]
        with patch.object(local_env, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary, executable, reader, toolkit, selection)
            mcp_path = state / "pi/mcp.json"
            mcp = json.loads(mcp_path.read_text())
            mcp["mcpServers"]["unrelated"] = {"command": "/retained/tool", "args": []}
            local_env.json_write(mcp_path, mcp, replace=True)
            local_env.setup(self.corpus, self.binary, executable, reader, toolkit, selection)
        self.assertEqual(json.loads(mcp_path.read_text())["mcpServers"]["unrelated"]["command"],
                         "/retained/tool")
        binding = json.loads(mcp_path.read_text())["mcpServers"]["the-librarian"]
        self.assertEqual(binding["command"], str(executable))
        self.assertEqual(binding["args"], ["--root", str(toolkit), "--reader", str(reader),
                                           "--manifest", str(selection)])
        saved = json.loads((state / "environment.json").read_text())
        self.assertEqual(saved["librarian_executable"], str(executable))
        self.assertEqual(saved["librarian_reader"], str(reader))
        self.assertEqual(saved["librarian_root"], str(toolkit))
        self.assertEqual(saved["librarian_selection"], str(selection))

    def test_setup_rejects_conflicting_saved_mcp_binding_without_mutation(self):
        path = self.state / "pi/mcp.json"
        config = json.loads(path.read_text())
        config["mcpServers"]["the-librarian"]["command"] = "/different/provider"
        local_env.json_write(path, config, replace=True)
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "Librarian binding differs"):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(path.read_bytes(), before)

    def test_explicit_librarian_binding_without_reader_omits_the_flag(self):
        # The current toolkit rejects --reader and loads its reader module from
        # --root, so a reader-free binding must not persist that flag.
        executable, _, selection = self.explicit_librarian()
        state = self.root / "current-toolkit-environment"
        toolkit = executable.parents[2]
        with patch.object(local_env, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary, executable, None, toolkit, selection)
        binding = json.loads((state / "pi/mcp.json").read_text())["mcpServers"]["the-librarian"]
        self.assertEqual(binding["args"], ["--root", str(toolkit), "--manifest", str(selection)])
        saved = json.loads((state / "environment.json").read_text())
        self.assertIsNone(saved["librarian_reader"])

    def test_explicit_librarian_tuple_and_prerequisites_are_required(self):
        executable, reader, selection = self.explicit_librarian()
        with self.assertRaisesRegex(RuntimeError, "together"):
            local_env.setup(self.corpus, self.binary, None, reader, self.corpus, None)
        toolkit = executable.parents[2]
        executable.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "not executable"):
            local_env.setup(self.corpus, self.binary, executable, reader, toolkit, selection)
        executable.write_text("#!/bin/sh\necho missing dependency >&2\nexit 1\n")
        executable.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "runtime/dependencies unavailable.*missing dependency"):
            local_env.setup(self.corpus, self.binary, executable, reader, toolkit, selection)

    def test_configure_librarian_and_setup_share_one_binding_check(self):
        executable, reader, selection = self.explicit_librarian()
        toolkit = executable.parents[2]
        executable.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "not executable"):
            local_env.configure_librarian(toolkit, executable, reader, selection)
        executable.write_text("#!/bin/sh\necho missing dependency >&2\nexit 1\n")
        executable.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "runtime/dependencies unavailable.*missing dependency"):
            local_env.configure_librarian(toolkit, executable, reader, selection)
        with patch.object(local_env, "check_librarian_binding", side_effect=RuntimeError("shared check")) as check, \
                self.assertRaisesRegex(RuntimeError, "shared check"):
            local_env.configure_librarian(toolkit, executable, reader, selection)
        check.assert_called_once()

    def test_explicit_librarian_selection_outside_root_is_rejected_without_writes(self):
        executable, reader, _ = self.explicit_librarian()
        state = self.root / "outside-selection-environment"
        outside = self.root / "outside-selection.json"
        outside.touch()
        with patch.object(local_env, "STATE", state), \
                self.assertRaisesRegex(RuntimeError, "within --librarian-root"):
            local_env.setup(self.corpus, self.binary, executable, reader,
                            executable.parents[2], outside)
        self.assertFalse(state.exists())

    def test_explicit_librarian_root_must_be_readable_and_searchable(self):
        executable, reader, _ = self.explicit_librarian()
        toolkit = executable.parents[2]
        real_access = os.access

        def access(path, mode):
            if Path(path) == toolkit and mode & os.X_OK:
                return False
            return real_access(path, mode)

        state = self.root / "non-searchable-root-environment"
        with patch.object(local_env, "STATE", state), \
                patch.object(local_env.os, "access", side_effect=access), \
                self.assertRaisesRegex(RuntimeError, "readable and searchable"):
            local_env.setup(self.corpus, self.binary, executable, reader, toolkit)

    def test_configure_librarian_rebinds_existing_environment_and_mcp(self):
        executable, _, selection = self.explicit_librarian()
        toolkit = executable.parents[2]
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_librarian(toolkit)
        saved = json.loads((self.state / "environment.json").read_text())
        self.assertEqual(saved["librarian_executable"], str(executable))
        self.assertIsNone(saved["librarian_reader"])
        self.assertEqual(saved["librarian_root"], str(toolkit))
        self.assertEqual(saved["librarian_selection"], str(selection))
        binding = json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]["the-librarian"]
        self.assertEqual(binding["command"], str(executable))
        self.assertEqual(binding["args"], ["--root", str(toolkit), "--manifest", str(selection)])

    def test_custom_and_existing_instance_librarian_mcp_names_are_supported_and_preserved(self):
        executable, selection, toolkit = self.audit_librarian()
        custom_state = self.root / "custom-instance-state"
        with patch.object(local_env, "STATE", custom_state), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(None, self.binary, executable, None, toolkit, selection,
                            librarian_mcp_name="team-librarian")
            saved_env = json.loads((custom_state / "environment.json").read_text())
            self.assertEqual(saved_env["librarian_mcp_name"], "team-librarian")
            mcp_servers = json.loads((custom_state / "pi/mcp.json").read_text())["mcpServers"]
            self.assertIn("team-librarian", mcp_servers)
            self.assertNotIn("the-librarian", mcp_servers)
            # Re-running setup and configure-librarian without --librarian-mcp-name preserves team-librarian.
            local_env.setup(None, self.binary)
            self.configure_quietly(toolkit, audit=True)
            mcp_servers = json.loads((custom_state / "pi/mcp.json").read_text())["mcpServers"]
            self.assertEqual(mcp_servers["team-librarian"]["args"][-3:],
                             ["--audit-log", "--agent-label", "pi-forge"])
            self.assertNotIn("the-librarian", mcp_servers)
        # Also auto-detects an existing *-librarian server in pi/mcp.json when environment.json lacks librarian_mcp_name.
        mcp_path = self.state / "pi/mcp.json"
        mcp = json.loads(mcp_path.read_text())
        mcp["mcpServers"]["instance-librarian"] = mcp["mcpServers"].pop("the-librarian")
        local_env.json_write(mcp_path, mcp, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
            self.configure_quietly(toolkit, audit=True)
        mcp_servers = json.loads(mcp_path.read_text())["mcpServers"]
        self.assertIn("instance-librarian", mcp_servers)
        self.assertNotIn("the-librarian", mcp_servers)

    def test_setup_cli_accepts_librarian_corpus_and_librarian_mcp_name_flags(self):
        executable, _, selection = self.explicit_librarian()
        toolkit = executable.parents[2]
        cli_state = self.root / "cli-state"
        with patch.object(local_env, "STATE", cli_state), \
                patch.object(sys, "argv", [
                    "local_env.py", "setup",
                    "--librarian-corpus", str(self.corpus),
                    "--librarian-executable", str(executable),
                    "--librarian-root", str(toolkit),
                    "--librarian-selection", str(selection),
                    "--librarian-mcp-name", "project-librarian",
                ]), contextlib.redirect_stdout(io.StringIO()):
            local_env.main()
        saved = json.loads((cli_state / "environment.json").read_text())
        self.assertEqual(saved["corpus"], str(self.corpus))
        self.assertEqual(saved["librarian_mcp_name"], "project-librarian")
        self.assertIn("project-librarian", json.loads((cli_state / "pi/mcp.json").read_text())["mcpServers"])

    def audit_librarian(self, supported=True):
        executable, _, selection = self.explicit_librarian()
        flags = "  --audit-log [AUDIT_LOG]\n  --agent-label AGENT_LABEL\n" if supported else ""
        executable.write_text(f"#!/bin/sh\ncat <<'EOF'\nusage: librarian-mcp [-h] --root ROOT\n"
                              f"{flags}  --diagnostics-log DIAGNOSTICS_LOG\nEOF\n")
        executable.chmod(0o755)
        return executable, selection, executable.parents[2]

    def pi_binding(self):
        return json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]["the-librarian"]

    def configure_quietly(self, *args, **kwargs):
        out = io.StringIO()
        with patch.object(local_env, "unmanaged_binding_candidates", return_value=kwargs.pop("unmanaged", [])), \
                contextlib.redirect_stdout(out):
            local_env.configure_librarian(*args, **kwargs)
        return out.getvalue()

    def test_configure_librarian_audit_adds_private_flags_with_pi_label_and_is_idempotent(self):
        executable, selection, toolkit = self.audit_librarian()
        mcp_path = self.state / "pi/mcp.json"
        mcp = json.loads(mcp_path.read_text())
        mcp["mcpServers"]["unrelated"] = {"command": "/retained/tool", "args": []}
        local_env.json_write(mcp_path, mcp, replace=True)
        output = self.configure_quietly(toolkit, audit=True)
        self.assertEqual(self.pi_binding()["args"], [
            "--root", str(toolkit), "--manifest", str(selection),
            "--audit-log", "--agent-label", "pi-forge"])
        self.assertEqual(self.pi_binding()["command"], str(executable))
        self.assertEqual(json.loads(mcp_path.read_text())["mcpServers"]["unrelated"]["command"], "/retained/tool")
        self.assertIn("Audit: enabled", output)
        self.assertIn("restart", output)
        first = mcp_path.read_bytes()
        self.configure_quietly(toolkit, audit=True)
        self.assertEqual(mcp_path.read_bytes(), first)
        self.assertEqual(mcp_path.stat().st_mode & 0o777, 0o600)

    def test_configure_librarian_without_audit_leaves_flags_off_and_says_so(self):
        _, selection, toolkit = self.audit_librarian()
        output = self.configure_quietly(toolkit, audit=True)
        output = self.configure_quietly(toolkit)
        self.assertNotIn("--audit-log", self.pi_binding()["args"])
        self.assertIn("Audit: disabled", output)

    def test_configure_librarian_rejects_unsupported_audit_flags_before_any_write(self):
        _, _, toolkit = self.audit_librarian(supported=False)
        before = {path: path.read_bytes() for path in (self.state / "pi/mcp.json", self.state / "environment.json")}
        copilot = self.root / "copilot/mcp.json"
        with self.assertRaisesRegex(RuntimeError, "--audit-log.*--agent-label.*reinstall"):
            self.configure_quietly(toolkit, audit=True, copilot_config=copilot)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertFalse(copilot.exists())
        # Without --audit the unsupported toolkit still binds, and the output flags the gap.
        self.assertIn("Audit: unavailable", self.configure_quietly(toolkit))

    def test_configure_librarian_copilot_binding_is_explicit_distinct_and_preserves_other_servers(self):
        executable, selection, toolkit = self.audit_librarian()
        copilot = self.root / "copilot/mcp.json"
        copilot.parent.mkdir()
        copilot.write_text(json.dumps({"mcpServers": {
            "other": {"command": "/other", "args": ["x"]},
            "the-librarian": {"tools": ["status", "get"], "timeout": 60000, "type": "local",
                              "command": "/old", "args": ["--root", "/old"]}}, "theme": "kept"}))
        # Copilot CLI writes its MCP config 0600; match it rather than the ambient umask.
        copilot.chmod(0o600)
        self.configure_quietly(toolkit, audit=True, copilot_config=copilot)
        saved = json.loads(copilot.read_text())
        self.assertEqual(saved["theme"], "kept")
        self.assertEqual(saved["mcpServers"]["other"], {"command": "/other", "args": ["x"]})
        binding = saved["mcpServers"]["the-librarian"]
        self.assertEqual(binding["args"], ["--root", str(toolkit), "--manifest", str(selection),
                                           "--audit-log", "--agent-label", "copilot"])
        self.assertEqual((binding["command"], binding["tools"], binding["type"], binding["cwd"]),
                         (str(executable), ["status", "get"], "local", str(toolkit)))
        self.assertNotEqual(binding["args"][-1], self.pi_binding()["args"][-1])
        first = copilot.read_bytes()
        self.configure_quietly(toolkit, audit=True, copilot_config=copilot)
        self.assertEqual(copilot.read_bytes(), first)
        self.assertEqual(copilot.stat().st_mode & 0o777, 0o600)

    def test_configure_librarian_copilot_preserves_its_own_existing_name_or_replaces_it_cleanly(self):
        executable, selection, toolkit = self.audit_librarian()
        self.configure_quietly(toolkit, librarian_mcp_name="team-librarian")
        copilot = self.root / "copilot/mcp.json"
        copilot.parent.mkdir()
        copilot.write_text(json.dumps({"mcpServers": {
            "the-librarian": {"tools": ["status", "get"], "timeout": 60000, "type": "local",
                              "command": "/old/librarian-mcp", "args": ["--root", "/old"]}}}))
        copilot.chmod(0o600)
        # Without an explicit --librarian-mcp-name, Copilot updates its existing "the-librarian" entry in place
        # rather than leaving an unaudited duplicate alongside "team-librarian".
        self.configure_quietly(toolkit, audit=True, copilot_config=copilot)
        servers = json.loads(copilot.read_text())["mcpServers"]
        self.assertEqual(set(servers), {"the-librarian"})
        self.assertEqual(servers["the-librarian"]["args"], [
            "--root", str(toolkit), "--manifest", str(selection),
            "--audit-log", "--agent-label", "copilot"])
        # With an explicit --librarian-mcp-name, Copilot renames its binding without leaving the old entry behind.
        self.configure_quietly(toolkit, audit=True, copilot_config=copilot,
                               librarian_mcp_name="team-librarian")
        servers = json.loads(copilot.read_text())["mcpServers"]
        self.assertEqual(set(servers), {"team-librarian"})
        self.assertEqual(servers["team-librarian"]["tools"], ["status", "get"])

    def test_librarian_mcp_name_collision_with_unrelated_server_is_rejected_without_writes(self):
        executable, selection, toolkit = self.audit_librarian()
        mcp_path = self.state / "pi/mcp.json"
        mcp = json.loads(mcp_path.read_text())
        mcp["mcpServers"]["docs"] = {"command": "/retained/docs-mcp", "args": []}
        local_env.json_write(mcp_path, mcp, replace=True)
        copilot = self.root / "copilot/mcp.json"
        copilot.parent.mkdir()
        copilot.write_text(json.dumps({"mcpServers": {
            "copilot-docs": {"command": "/retained/copilot-docs", "args": []}}}))
        copilot.chmod(0o600)
        before = {path: path.read_bytes() for path in (mcp_path, self.state / "environment.json", copilot)}
        with self.assertRaisesRegex(RuntimeError, "already used by a non-Librarian MCP server"):
            self.configure_quietly(toolkit, copilot_config=copilot, librarian_mcp_name="docs")
        with self.assertRaisesRegex(RuntimeError, "already used by a non-Librarian MCP server"):
            self.configure_quietly(toolkit, copilot_config=copilot, librarian_mcp_name="copilot-docs")
        with self.assertRaisesRegex(RuntimeError, "already used by a non-Librarian MCP server"):
            local_env.setup(self.corpus, self.binary, executable, None, toolkit, selection,
                            librarian_mcp_name="docs")
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_configure_librarian_reports_unmanaged_bindings_without_modifying_them(self):
        _, _, toolkit = self.audit_librarian()
        glob = self.root / "global-copilot.json"
        repo = self.root / "repo-pi.json"
        glob.write_text(json.dumps({"mcpServers": {"team-librarian": {
            "command": "/x/.venv/bin/librarian-mcp", "args": ["--root", "/x"]}}}))
        repo.write_text(json.dumps({"mcpServers": {"custom-lib": {
            "command": "/x/.venv/bin/librarian-mcp",
            "args": ["--root", "/x", "--audit-log", "--agent-label", "custom"]}, "kata": {"command": "kata"}}}))
        before = (glob.read_bytes(), repo.read_bytes())
        output = self.configure_quietly(toolkit, audit=True, unmanaged=[glob, repo, self.root / "absent.json"])
        self.assertEqual((glob.read_bytes(), repo.read_bytes()), before)
        self.assertIn(f"Unmanaged binding {glob}: team-librarian has no audit flags; not modified", output)
        self.assertIn("--audit-log --agent-label", output)
        self.assertIn(f"Unmanaged binding {repo}: custom-lib audit label custom; not modified", output)
        self.assertEqual(output.count("Unmanaged binding"), 2)

    def test_setup_accepts_audited_saved_pi_binding(self):
        executable, selection, toolkit = self.audit_librarian()
        with patch.object(local_env, "STATE", self.root / "explicit-environment"), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary, executable, None, toolkit, selection)
            self.configure_quietly(toolkit, audit=True)
            local_env.setup(self.corpus, self.binary, executable, None, toolkit, selection)
            saved = json.loads((local_env.STATE / "pi/mcp.json").read_text())
            self.assertEqual(saved["mcpServers"]["the-librarian"]["args"][-3:],
                             ["--audit-log", "--agent-label", "pi-forge"])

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
        with patch.object(local_env, "verify_pi", side_effect=RuntimeError("expected Pi")), \
                self.assertRaisesRegex(RuntimeError, "expected Pi"):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(json.loads(path.read_text()), stale)

    def test_default_offset_keeps_existing_ports_and_saved_settings(self):
        self.assertNotIn("port_offset", json.loads((self.state / "environment.json").read_text()))
        self.assertIn("port = 18091\n", (self.state / "forge/config.toml").read_text())
        self.assertIn('listen = "127.0.0.1:17777"', (self.state / "kata/config.toml").read_text())
        self.assertEqual(local_env.PORTS, (17373, 17374, 17777, 18080, 18091))

    def test_port_offset_moves_every_generated_endpoint(self):
        self.addCleanup(local_env.configure_ports, local_env.PORT_OFFSET)
        local_env.configure_ports(1000)
        state = self.root / "offset-environment"
        patch.object(local_env, "STATE", state).start()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(json.loads((state / "environment.json").read_text())["port_offset"], 1000)
        forge = local_env.validate_forge_config()
        self.assertEqual((forge["port"], forge["mcp"]["port"]), (19091, 19092))
        self.assertEqual(forge["roborev"]["endpoint"], "http://127.0.0.1:18373")
        local_env.validate_roborev_config()
        local_env.validate_kata_config()
        self.assertIn('url = "http://127.0.0.1:18777"', (state / "kata/config.toml").read_text())
        servers = json.loads((state / "pi/mcp.json").read_text())["mcpServers"]
        self.assertEqual(servers["kata"]["env"]["KATA_SERVER"], "http://127.0.0.1:18777")
        self.assertEqual(servers["kenn-forge"]["url"], "http://127.0.0.1:19092/mcp")
        env = local_env.base_environment()
        self.assertEqual(env["KATA_SERVER"], "http://127.0.0.1:18777")
        self.assertEqual(env["KENN_FORGE_API_URL"], "http://127.0.0.1:19091")
        self.assertIn("19080", local_env.agentsview_command())
        self.assertEqual(local_env.PORTS, (18373, 18374, 18777, 19080, 19091))
        self.assertEqual(local_env.SERVICE_PORTS["roborev"], (18373, 18374))
        with patch.object(local_env.socket, "socket") as probe:
            local_env.check_ports()
        bound = [call.args[0][1] for call in probe.return_value.__enter__.return_value.bind.call_args_list]
        self.assertEqual(bound, list(local_env.PORTS))
        local_env.configure_ports(0)
        with self.assertRaisesRegex(RuntimeError, "differs from the saved port_offset 1000"):
            local_env.settings()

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
        with patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        extension = self.state / "pi/extensions/forge-workspace"
        self.assertTrue((extension / "index.ts").is_file())
        self.assertEqual(extension.stat().st_mode & 0o777, 0o700)
        self.assertEqual((extension / "index.ts").stat().st_mode & 0o777, 0o600)
        self.assertIn("[mcp]\nenabled = true", (self.state / "forge/config.toml").read_text())
        self.assertEqual((self.state / "pi/mcp.json").stat().st_mode & 0o777, 0o600)

    def test_forge_extension_directory_replaces_stale_and_edited_files(self):
        patch.object(local_env, "RUNTIME_ROOT", local_env.ROOT).start()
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

    def test_isolated_gitconfig_and_forge_runtime_env_passthrough(self):
        (self.state / "home/.gitconfig").unlink(missing_ok=True)
        host_gitconfig = self.root / "host.gitconfig"
        host_gitconfig.write_text(
            "[http]\n\tsslCAinfo = /etc/ssl/certs/ca-certificates.crt\n"
            "[user]\n\tname = Test Engineer\n\temail = engineer@example.gov\n"
        )
        local_env.seed_isolated_gitconfig(self.state / "home", host_config=host_gitconfig)
        gitconfig_text = (self.state / "home/.gitconfig").read_text()
        self.assertIn("name = Test Engineer", gitconfig_text)
        self.assertIn("email = engineer@example.gov", gitconfig_text)
        self.assertIn("sslCAinfo = /etc/ssl/certs/ca-certificates.crt", gitconfig_text)
        self.assertIn("auth git-credential", gitconfig_text)
        ignore_text = (self.state / "home/.config/git/ignore").read_text()
        self.assertIn("/AGENTS.override.md", ignore_text)
        self.assertIn("/.superpowers/", ignore_text)

        self.provider()
        self.key()
        with patch.dict(os.environ, {
            "KENN_FORGE_RUNTIME_SESSION_KEY": "ws_runtime_123",
            "KENN_FORGE_API_URL": "http://127.0.0.1:18091",
        }):
            _, env = local_env.pi_launch(["--no-session", "-p", "Synthetic test"])
        self.assertEqual(env["KENN_FORGE_RUNTIME_SESSION_KEY"], "ws_runtime_123")
        self.assertEqual(env["KENN_FORGE_API_URL"], "http://127.0.0.1:18091")
        self.assertIn(str(local_env.JQ_BINARY.parent), env["PATH"].split(os.pathsep))
        self.assertIn(str(local_env.PYDEPS_DIR / "bin"), env["PATH"].split(os.pathsep))
        self.assertEqual(env["PATH"].split(os.pathsep)[-1], str(Path.home() / ".local/bin"))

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

    def test_intake_profile_loads_intake_contract_not_coder_context(self):
        self.provider()
        self.key()
        _, agents = self.forge_agents()
        profile = agents[local_env.JIRA_INTAKE_TARGET]
        bucket = self.state / "private-bucket"
        bucket.mkdir()
        (self.state / "forge/jira-collector-bucket").symlink_to(bucket, target_is_directory=True)
        with patch.dict(os.environ, profile["env"]):
            cmd, env = local_env.pi_launch(profile["command"][1:])
        self.assertIn("--no-context-files", cmd)
        self.assertIn("--no-extensions", cmd)
        self.assertEqual(Path(cmd[cmd.index("--append-system-prompt") + 1]).name, "jira-intake.md")
        self.assertEqual(Path(env["JIRA_COLLECTOR_BUCKET"]), bucket.resolve())

    def test_provider_reads_the_key_through_the_helper_command_per_request(self):
        self.provider()
        helper = str(local_env.RUNTIME_ROOT / "scripts/usai-key.py")
        api_key = json.loads((self.state / "pi/models.json").read_text())["providers"]["usai"]["apiKey"]
        self.assertTrue(api_key.startswith("!"))
        self.assertEqual(shlex.split(api_key[1:]), [sys.executable, helper])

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

    def test_selected_model_removed_from_catalog_fails_before_loading_key(self):
        self.provider()
        path = self.state / "pi/models.json"
        config = json.loads(path.read_text())
        config["providers"]["usai"]["models"] = [{"id": "new-unverified-model"}]
        local_env.json_write(path, config, replace=True)
        with patch.object(local_env, "load_usai_key") as key, \
                self.assertRaisesRegex(RuntimeError, "missing from pi/models.json"):
            local_env.pi_launch(["--no-session", "-p", "Synthetic test"])
        key.assert_not_called()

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

    def test_setup_installs_tracked_coder_contract(self):
        installed = self.state / "pi/AGENTS.md"
        self.assertEqual(installed.read_text(), local_env.CODER_CONTRACT.read_text())
        self.assertEqual(installed.read_text().count("- **Tests:**"), 1)  # Pi and Forge-launched Pi
        self.assertEqual(installed.stat().st_mode & 0o777, 0o600)
        installed.write_text("stale\n")
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        self.assertEqual(installed.read_text(), local_env.CODER_CONTRACT.read_text())

    def test_coder_contract_owns_coder_duties_once(self):
        text = local_env.CODER_CONTRACT.read_text()
        for duty in ("amend", "roborev show", "structural", "as evidence",
                     ".local/plans/", "merge",
                     "roborev review --branch --wait --min-severity medium",
                     "at most once per", "at most one focused fix pass",
                     "pause publication", "out-of-scope findings open",
                     "Pi enforces this", "possible review loop"):
            self.assertIn(duty, text)
        self.assertNotIn("gh pr create", text)  # Forge delivery lives in the forge-workspace extension
        self.assertLess(len(text), 4096)
        self.assertIn("`mktemp`", text)
        self.assertNotIn("repeat until", text)

    def test_review_budget_has_one_detailed_source_and_short_pointers(self):
        root = Path(__file__).resolve().parents[1]
        agents = " ".join((root / "AGENTS.md").read_text().split())
        for phrase in ("at most one branch review plus one verified fix pass",
                       "context/engineering-workflow.md#bounded-delivery-review-and-dispositions"):
            self.assertIn(phrase, agents)
        guide = " ".join((root / "context/engineering-workflow.md").read_text().split())
        for phrase in ("full-branch reviews", "`roborev refine`", "addresses only the findings",
                       "`roborev review <sha>`", "loop self-check", "Copilot has no runtime hook"):
            self.assertIn(phrase, guide)
        forge = (root / "scripts/pi-extensions/forge-workspace/prompts.ts").read_text()
        for phrase in ("Pi enforces the review budget", "unscoped `roborev fix`",
                       "addresses only the findings recorded in the first review"):
            self.assertIn(phrase, forge)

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

    def test_credential_free_mcp_command(self):
        for subcmd in (["mcp", "list"], ["list"], ["config"]):
            with self.subTest(subcmd=subcmd):
                command, env = local_env.pi_launch(subcmd)
                self.assertEqual(command, ["/usr/bin/pi", *subcmd])
                self.assertNotIn("USAI_API_KEY", env)

    def test_terminal_uses_separate_private_socket_and_native_copilot_home(self):
        with patch.object(local_env.shutil, "which", return_value="/usr/bin/tmux"), \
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
        for name in ("", "-pi", "pi:1", "pi.work", "*", "pi;echo", "x" * 49):
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "session names"):
                local_env.terminal_launch("stop", name)
        with self.assertRaisesRegex(RuntimeError, "terminal action"):
            local_env.terminal_launch("kill-server")
        with patch.object(local_env.shutil, "which", return_value=None):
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

        with patch.object(local_env.subprocess, "run", side_effect=install) as run:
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

    def test_configure_provider_populates_usai_subagent_settings(self):
        path = self.state / "pi/settings.json"
        local_env.json_write(path, {"defaultThinkingLevel": "off"}, replace=True)
        self.provider()
        saved = json.loads(path.read_text())
        self.assertEqual(saved["defaultProvider"], "usai")
        self.assertEqual(saved["defaultModel"], "demo-model")
        self.assertEqual(saved["subagents"]["defaultProvider"], "usai")
        self.assertEqual(saved["subagents"]["defaultModel"], "inherit")
        self.assertEqual(saved["subagents"]["toolActivation"], "eager")
        self.assertEqual(saved["subagents"]["modelScope"]["allow"], ["inherit", "usai/*"])
        for name in ("delegate", "oracle", "reviewer", "scout", "worker"):
            self.assertEqual(saved["subagents"]["agentOverrides"][name]["model"], "inherit")
        for disabled_name in local_env.PI_DISABLED_BUILTIN_SUBAGENTS:
            self.assertTrue(saved["subagents"]["agentOverrides"][disabled_name]["disabled"])
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_provider(
                "https://usai.example.test/v1", "claude-sonnet-5.5", "openai-completions",
                review_model="gemini-4-argon",
            )
        paired = json.loads(path.read_text())
        self.assertEqual(
            paired["subagents"]["agentOverrides"]["reviewer"]["model"],
            "usai/gemini-4-argon",
        )
        for name in ("delegate", "oracle", "scout", "worker"):
            self.assertEqual(paired["subagents"]["agentOverrides"][name]["model"], "inherit")

    def test_review_extension_installation_reports_failure_and_wrong_profile(self):
        with patch.object(local_env.subprocess, "run", side_effect=local_env.subprocess.CalledProcessError(
                1, ["pi", "install"])):
            with self.assertRaises(local_env.subprocess.CalledProcessError):
                local_env.install_pi_extensions()
        with patch.object(local_env.subprocess, "run"):
            with self.assertRaisesRegex(RuntimeError, "isolated profile"):
                local_env.install_pi_extensions()

    def test_roborev_selected_native_binary_is_shared_by_commands_and_child_path(self):
        binary = self.root / "native/bin/roborev"
        binary.parent.mkdir(parents=True)
        binary.touch()
        binary.chmod(0o755)
        local_env.json_write(self.state / "roborev-service.json",
                             {"unit": local_env.ROBOREV_UNIT, "binary": str(binary)})
        self.assertEqual(local_env.roborev_command()[0], str(binary))
        env = local_env.base_environment()
        self.assertEqual(env["PATH"].split(os.pathsep)[1], str(binary.parent))
        self.assertEqual(env["ENGINEER_RUNTIME_ROOT"], str(local_env.RUNTIME_ROOT))
        binary.unlink()
        with self.assertRaisesRegex(RuntimeError, "missing executable"):
            local_env.roborev_command()
        local_env.json_write(self.state / "roborev-service.json",
                             {"binary": "relative/roborev"}, replace=True)
        with self.assertRaisesRegex(RuntimeError, "absolute path"):
            local_env.roborev_binary()

    def test_roborev_warnings_distinguish_managed_and_unmanaged_processes(self):
        proc = self.root / "proc"
        for pid, cmd in ((111, b"/native/roborev\0daemon\0run\0"),
                         (222, b"/native/roborev\0daemon\0run\0"),
                         (333, b"/native/roborev\0status\0")):
            entry = proc / str(pid)
            entry.mkdir(parents=True)
            (entry / "cmdline").write_bytes(cmd)
        with patch.object(local_env, "user_service_pid", return_value=111), \
                patch.object(local_env, "supervisor", return_value=None), \
                patch.object(local_env.socket, "socket") as socket:
            socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            warnings = local_env.roborev_warnings(proc_root=proc)
            self.assertEqual(len(warnings), 1)
            self.assertIn("PID 222", warnings[0])
            socket.return_value.__enter__.return_value.connect_ex.return_value = 0
            warnings = local_env.roborev_warnings(proc_root=proc)
            self.assertEqual(sum("7373" in w for w in warnings), 2)
        with patch.object(local_env, "user_service_pid", side_effect=RuntimeError("inactive")), \
                patch.object(local_env, "supervisor", return_value={"children": {"roborev": 111}}), \
                patch.object(local_env.socket, "socket") as socket:
            socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            self.assertEqual(len(local_env.roborev_warnings(proc_root=proc)), 1)
        with patch.object(local_env, "user_service_pid", return_value=111), \
                patch.object(local_env, "supervisor", side_effect=RuntimeError("stale identity")), \
                patch.object(local_env.socket, "socket") as socket:
            socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            self.assertEqual(len(local_env.roborev_warnings(proc_root=proc)), 1)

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

    def test_invalid_key_does_not_appear_in_error(self):
        for bad in ("test-only-token\nanother-line", "test-only-token\x00"):
            with self.subTest(), self.assertRaises(RuntimeError) as error:
                local_env.validate_key(bad)
            self.assertNotIn(bad, str(error.exception))

    def test_model_and_key_overrides_are_rejected(self):
        for flag in ("--api-key", "--api-key=anything", "--provider", "--model=other"):
            with self.subTest(flag=flag), self.assertRaisesRegex(RuntimeError, "saved USAi model"):
                local_env.pi_launch([flag])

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

    def test_pid_reuse_is_not_signaled(self):
        local_env.json_write(self.state / "runtime/supervisor.json",
                             {"pid": os.getpid(), "start_time": "not-the-current-process"})
        with patch.object(local_env.os, "kill") as kill, self.assertRaisesRegex(RuntimeError, "reused"):
            local_env.stop()
        kill.assert_not_called()

    def save_exited_supervisor(self):
        with local_env.subprocess.Popen(
                [local_env.sys.executable, "-c", "pass"],
                stdout=local_env.subprocess.DEVNULL, stderr=local_env.subprocess.DEVNULL) as process:
            process.wait(timeout=10)
        path = self.state / "runtime/supervisor.json"
        local_env.json_write(path, {"pid": process.pid, "start_time": "previous-instance"})
        return path

    def test_status_retains_stale_metadata_and_reports_independent_services(self):
        path = self.save_exited_supervisor()
        before = path.read_bytes()
        external = {"agentsview": {"unit": local_env.AGENTSVIEW_UNIT, "pid": 123}}
        errors = io.StringIO()
        with patch.object(local_env, "managed_services", return_value=external):
            with contextlib.redirect_stderr(errors):
                result = local_env.status()
        self.assertEqual(result["stack"], "stopped")
        self.assertIsNone(result["supervisor"])
        self.assertEqual(result["agentsview_service"], external["agentsview"])
        self.assertIsNone(result["forge"])
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("stale supervisor metadata retained", errors.getvalue())

    def test_stop_with_exited_supervisor_signals_nothing_and_retains_metadata(self):
        path = self.save_exited_supervisor()
        before = path.read_bytes()
        output = io.StringIO()
        with patch.object(local_env.os, "kill") as kill:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                local_env.stop()
        kill.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("No live supervisor", output.getvalue())
        self.assertIn("no process was signaled", output.getvalue())
        self.assertFalse((self.state / "runtime/shutdown.json").exists())

    def test_stop_without_supervisor_metadata_signals_nothing(self):
        with patch.object(local_env.os, "kill") as kill:
            with contextlib.redirect_stdout(io.StringIO()):
                local_env.stop()
        kill.assert_not_called()

    def test_supervisor_read_errors_remain_visible(self):
        local_env.json_write(self.state / "runtime/supervisor.json",
                             {"pid": os.getpid(), "start_time": "current"})
        with patch.object(local_env, "process_identity", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                local_env.supervisor()

    def test_key_handoff_accepts_piped_stdin_and_rejects_invalid_pipe(self):
        for invalid in ("", "   \n", "two-lines\nsecond-line\n"):
            with self.subTest(invalid=invalid), \
                    patch.object(local_env.sys, "stdin", io.StringIO(invalid)):
                with self.assertRaisesRegex(RuntimeError, "one nonempty token"):
                    local_env.set_key()
            self.assertFalse((self.state / "secrets/usai-api-key").exists())
        output = io.StringIO()
        with patch.object(local_env.sys, "stdin", io.StringIO("piped-test-only-token\n")), \
                patch.object(local_env.getpass, "getpass", side_effect=AssertionError("tty prompt")), \
                contextlib.redirect_stdout(output):
            local_env.set_key()
        path = self.state / "secrets/usai-api-key"
        self.assertEqual(local_env.load_usai_key(), "piped-test-only-token")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("piped-test-only-token", output.getvalue())

    def test_private_only_key_handoff_does_not_read_or_change_global_profiles(self):
        self.cli_providers()
        before = {path.name: path.read_bytes() for path in self.global_pi.iterdir()}
        with patch.object(local_env.sys.stdin, "isatty", return_value=True), \
                patch.object(local_env.getpass, "getpass", return_value="test-only-token"), \
                patch.object(local_env, "link_cli_key", side_effect=AssertionError("global access")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            local_env.set_key(private_only=True)
        self.assertEqual(local_env.load_usai_key(), "test-only-token")
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.global_pi.iterdir()})
        self.assertIn("Global Pi credentials were not changed", output.getvalue())

    def cli_providers(self):
        models = {"providers": {
            "usai": {"apiKey": "old-test-only-token", "models": [{"id": "retained"}]},
            "other": {"apiKey": "$OTHER_KEY"},
        }}
        settings = {"theme": "retained", "packages": ["retained-package"], "litellm": {
            "providers": {"litellm-usai": {"apiKey": "!old-helper", "baseUrl": "https://usai.example.test"}},
            "mcp": {"enabled": False},
        }}
        for name, config in (("models.json", models), ("settings.json", settings)):
            (self.global_pi / name).write_text(json.dumps(config))
            (self.global_pi / name).chmod(0o644)
        return models, settings

    def test_set_key_links_both_profiles_without_copying_token_or_settings(self):
        models, settings = self.cli_providers()
        before = (self.state / "pi/settings.json").read_bytes()
        output = io.StringIO()
        for token in ("first-test-only-token", "rotated-test-only-token"):
            with patch.object(local_env.sys.stdin, "isatty", return_value=True):
                with patch.object(local_env.getpass, "getpass", return_value=token):
                    with contextlib.redirect_stdout(output):
                        local_env.set_key()
            self.assertEqual(local_env.load_usai_key(), token)
            cli_models = json.loads((self.global_pi / "models.json").read_text())
            cli_settings = json.loads((self.global_pi / "settings.json").read_text())
            command = cli_models["providers"]["usai"]["apiKey"]
            self.assertTrue(command.startswith("!"))
            self.assertIn(str(local_env.RUNTIME_ROOT / "scripts/usai-key.py"), command)
            if local_env.RUNTIME_ROOT != local_env.ROOT:
                self.assertNotIn(str(local_env.ROOT / "scripts/usai-key.py"), command)
            self.assertEqual(cli_settings["litellm"]["providers"]["litellm-usai"]["apiKey"], command)
            models["providers"]["usai"]["apiKey"] = command
            settings["litellm"]["providers"]["litellm-usai"]["apiKey"] = command
            self.assertEqual(cli_models, models)
            self.assertEqual(cli_settings, settings)
            for name in ("models.json", "settings.json"):
                path = self.global_pi / name
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(token, path.read_text())
            self.assertNotIn(token, output.getvalue())
        self.assertEqual((self.state / "pi/settings.json").read_bytes(), before)
        self.assertEqual((self.state / "secrets/usai-api-key").stat().st_mode & 0o777, 0o600)
        self.assertIn("2 existing global Pi", output.getvalue())

    def test_set_key_does_not_create_unconfigured_global_providers(self):
        output = io.StringIO()
        with patch.object(local_env.sys.stdin, "isatty", return_value=True):
            with patch.object(local_env.getpass, "getpass", return_value="test-only-token"):
                with contextlib.redirect_stdout(output):
                    local_env.set_key()
        self.assertEqual(local_env.load_usai_key(), "test-only-token")
        self.assertEqual(list(self.global_pi.iterdir()), [])
        self.assertIn("0 existing global Pi", output.getvalue())

    def test_cli_key_link_rejects_symlink_without_replacing_private_key(self):
        self.cli_providers()
        self.key()
        path = self.global_pi / "settings.json"
        content = path.read_bytes()
        path.unlink()
        target = self.root / "outside-settings"
        target.write_bytes(content)
        path.symlink_to(target)
        before = (self.global_pi / "models.json").read_bytes()
        with patch.object(local_env.sys.stdin, "isatty", return_value=True):
            with patch.object(local_env.getpass, "getpass", return_value="new-test-only-token"):
                with self.assertRaises(OSError):
                    local_env.set_key()
        self.assertEqual((self.global_pi / "models.json").read_bytes(), before)
        self.assertEqual(target.read_bytes(), content)
        self.assertEqual(local_env.load_usai_key(), "test-only-token")

    def test_cli_key_link_rejects_writable_config_and_saved_auth_override(self):
        self.cli_providers()
        path = self.global_pi / "models.json"
        before = path.read_bytes()
        path.chmod(0o666)
        with self.assertRaisesRegex(RuntimeError, "non-writable-by-others"):
            local_env.link_cli_key()
        path.chmod(0o644)
        local_env.json_write(self.global_pi / "auth.json", {
            "litellm-usai": {"type": "api_key", "key": "test-only-token"},
        })
        with self.assertRaisesRegex(RuntimeError, "auth.json overrides"):
            local_env.link_cli_key()
        self.assertEqual(path.read_bytes(), before)

    def test_cli_key_link_invalid_config_does_not_partially_update_other_profile(self):
        self.cli_providers()
        path = self.global_pi / "settings.json"
        before = (self.global_pi / "models.json").read_bytes()
        for config in ([], {"litellm": []}, {"litellm": {"providers": []}}):
            path.write_text(json.dumps(config))
            with self.subTest(config=config), self.assertRaises(RuntimeError):
                local_env.link_cli_key()
            self.assertEqual((self.global_pi / "models.json").read_bytes(), before)

    def test_set_key_rejects_unsafe_private_key_before_changing_cli_configs(self):
        self.cli_providers()
        self.key()
        (self.state / "secrets/usai-api-key").chmod(0o644)
        before = {name: (self.global_pi / name).read_bytes() for name in ("models.json", "settings.json")}
        with patch.object(local_env.sys.stdin, "isatty", return_value=True):
            with patch.object(local_env.getpass, "getpass", return_value="new-test-only-token"):
                with self.assertRaisesRegex(RuntimeError, "private regular file"):
                    local_env.set_key()
        for name, content in before.items():
            self.assertEqual((self.global_pi / name).read_bytes(), content)

    def test_credential_helper_reads_current_private_key_without_logs(self):
        for token in ("first-test-only-token", "rotated-test-only-token"):
            local_env.private_write(self.state / "secrets/usai-api-key", token + "\n", replace=True)
            output, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                runpy.run_path(str(local_env.ROOT / "scripts/usai-key.py"))
            self.assertEqual(output.getvalue(), token + "\n")
            self.assertEqual(errors.getvalue(), "")

    def test_credential_helper_missing_key_fails_explicitly_without_stdout(self):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            with self.assertRaises(SystemExit) as error:
                runpy.run_path(str(local_env.ROOT / "scripts/usai-key.py"))
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("ERROR:", errors.getvalue())

    def test_model_discovery_saves_only_metadata_without_changing_provider(self):
        self.provider()
        self.key()
        provider_before = (self.state / "pi/models.json").read_bytes()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({
            "data": [{"id": "model-b"}, {"id": "model-a"}, {"id": "model-b"}],
        }).encode()
        output = io.StringIO()
        with patch.object(local_env.urllib.request, "build_opener", return_value=opener):
            with contextlib.redirect_stdout(output):
                ids = local_env.list_models("https://usai.example.test/v1/")
        self.assertEqual(ids, ["model-a", "model-b"])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://usai.example.test/v1/models")
        saved = (self.state / "usai-models.json").read_text()
        self.assertNotIn("test-only-token", saved + output.getvalue())
        self.assertEqual((self.state / "pi/models.json").read_bytes(), provider_before)
        self.assertEqual((self.state / "usai-models.json").stat().st_mode & 0o777, 0o600)

    def test_model_discovery_refuses_redirects_and_does_not_log_body(self):
        self.key()
        opener = MagicMock()
        opener.open.side_effect = urllib.error.HTTPError(
            "https://usai.example.test/v1/models", 302, "redirect", {}, None)
        with patch.object(local_env.urllib.request, "build_opener", return_value=opener) as build:
            with self.assertRaisesRegex(RuntimeError, "redirects are refused"):
                local_env.list_models("https://usai.example.test/v1")
            handler = build.call_args.args[0]
            self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, "https://other.example"))
        self.assertFalse((self.state / "usai-models.json").exists())

    def test_invalid_model_list_preserves_previous_catalog(self):
        self.key()
        saved = self.state / "usai-models.json"
        local_env.json_write(saved, {"models": ["retained"]})
        before = saved.read_bytes()
        opener = MagicMock()
        for payload in ({"data": []}, {"data": [{"id": None}]}, {"other": []}):
            opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(payload).encode()
            with self.subTest(payload=payload):
                with patch.object(local_env.urllib.request, "build_opener", return_value=opener):
                    with self.assertRaises(RuntimeError):
                        local_env.list_models("https://usai.example.test/v1")
                self.assertEqual(saved.read_bytes(), before)

    def direct_api_dirs(self):
        return [str(self.home / ".agentsview/direct-api"),
                str(self.state / "home/.agentsview/direct-api")]

    def tracking_sources(self):
        copilot = self.root / "copilot"
        (copilot / "session-state").mkdir(parents=True)
        pi = self.root / "pi-sessions"
        pi.mkdir()
        path = self.state / "agentsview/config.toml"
        local_env.private_write(path, '# retained comment\ncursor_secret = "test-only-secret"\n')
        patch.object(local_env, "agentsview_request", return_value={
            "session_providers": [{"id": "copilot"}, {"id": "pi"}, {"id": "direct-api"}, {"id": "claude"}],
        }).start()
        return copilot, pi, path

    def test_private_pi_tracking_is_offline_and_only_uses_private_sessions(self):
        direct_api = self.direct_api_dirs()
        with patch.object(local_env, "agentsview_request", side_effect=AssertionError("network")), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_private_pi_tracking()
        config_path = self.state / "agentsview/config.toml"
        config = local_env.tomllib.loads(config_path.read_text())
        self.assertEqual(config["archive_content"], "usage")
        self.assertEqual(config["agents"], {
            "copilot": {"dirs": [str(self.state / "copilot")]},
            "pi": {"dirs": [str(self.state / "pi/sessions")]},
            "direct-api": {"dirs": direct_api},
        })
        self.assertFalse((self.state / "copilot").exists())
        self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        metadata = self.state / "agentsview-tracking.json"
        saved_metadata = json.loads(metadata.read_text())
        self.assertEqual(saved_metadata["copilot_dir"], str(self.state / "copilot"))
        self.assertEqual(saved_metadata["pi_dirs"], [str(self.state / "pi/sessions")])
        before = (config_path.read_bytes(), metadata.read_bytes())
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_private_pi_tracking()
        self.assertEqual(before, (config_path.read_bytes(), metadata.read_bytes()))

    def test_configure_agentsview_pricing_is_idempotent_and_rejects_conflicts(self):
        config_path = self.state / "agentsview/config.toml"
        local_env.private_write(config_path, 'archive_content = "usage"\n')
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_agentsview_pricing()
        config = local_env.tomllib.loads(config_path.read_text())
        self.assertEqual(
            config["custom_model_pricing"],
            {model: {"price_as": target} for model, target in local_env.USAI_PRICE_AS.items()},
        )
        before = config_path.read_bytes()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_agentsview_pricing()
        self.assertEqual(config_path.read_bytes(), before)
        conflicting = 'archive_content = "usage"\n[custom_model_pricing."gpt-6-luna-guardrails-high"]\nprice_as = "gpt-5.2"\n'
        local_env.private_write(config_path, conflicting, replace=True)
        with self.assertRaisesRegex(RuntimeError, "gpt-6-luna-guardrails-high differs"):
            local_env.configure_agentsview_pricing()

    def test_private_pi_tracking_preserves_existing_configured_sources(self):
        copilot, pi, config = self.tracking_sources()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_tracking(copilot, [pi], "usage")
        metadata = self.state / "agentsview-tracking.json"
        before = (config.read_bytes(), metadata.read_bytes())
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_private_pi_tracking()
        self.assertEqual(before, (config.read_bytes(), metadata.read_bytes()))

    def test_private_pi_tracking_rejects_missing_or_differing_direct_api(self):
        config = self.state / "agentsview/config.toml"
        sessions = json.dumps([str(self.state / "pi/sessions")])
        old = f'archive_content = "usage"\n\n[agents.pi]\ndirs = {sessions}\n'
        local_env.json_write(self.state / "agentsview-tracking.json",
                             {"copilot_dir": None, "pi_dirs": [], "archive_content": "usage"})
        for text in (old, old + '\n[agents.direct-api]\ndirs = ["/elsewhere"]\n'):
            with self.subTest(text=text):
                local_env.private_write(config, text, replace=True)
                with self.assertRaisesRegex(RuntimeError, "direct-api directories differ"):
                    local_env.configure_private_pi_tracking()
                self.assertEqual(config.read_text(), text)

    def test_private_pi_tracking_rejects_unconfigured_existing_settings(self):
        config = self.state / "agentsview/config.toml"
        local_env.private_write(config, 'archive_content = "full"\n')
        with self.assertRaisesRegex(RuntimeError, "existing AgentsView"):
            local_env.configure_private_pi_tracking()
        self.assertEqual(config.read_text(), 'archive_content = "full"\n')
        self.assertFalse((self.state / "agentsview-tracking.json").exists())

    def test_tracking_preserves_config_and_scopes_sources(self):
        copilot, pi, path = self.tracking_sources()
        direct_api = self.direct_api_dirs()
        before = path.read_text()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            local_env.configure_tracking(copilot, [pi, self.state / "pi/sessions"], "usage")
        config = local_env.tomllib.loads(path.read_text())
        self.assertIn(before, path.read_text())
        self.assertEqual(config["archive_content"], "usage")
        self.assertEqual(config["disabled_agents"], ["claude"])
        self.assertEqual(config["agents"]["direct-api"]["dirs"], direct_api)
        for directory in direct_api:
            self.assertTrue(Path(directory).is_dir())
        self.assertEqual(config["agents"]["copilot"]["dirs"], [str(copilot)])
        self.assertEqual(config["agents"]["pi"]["dirs"], [str(pi), str(self.state / "pi/sessions")])
        self.assertNotIn("test-only-secret", output.getvalue())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_tracking_rerun_preserves_config_bytes(self):
        copilot, pi, path = self.tracking_sources()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_tracking(copilot, [pi], "usage")
            before = path.read_bytes()
            local_env.configure_tracking(copilot, [pi], "usage")
        self.assertEqual(path.read_bytes(), before)

    def test_tracking_refuses_overwriting_different_archive_policy(self):
        copilot, pi, path = self.tracking_sources()
        local_env.private_write(path, 'archive_content = "full"\n', replace=True)
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "archive_content differs"):
            local_env.configure_tracking(copilot, [pi], "usage")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.state / "agentsview-tracking.json").exists())

    def test_tracking_rejects_wrong_copilot_root(self):
        _, pi, _ = self.tracking_sources()
        with self.assertRaisesRegex(RuntimeError, "session-state"):
            local_env.configure_tracking(pi, [pi], "usage")

    def test_tracking_refuses_busy_config_without_writes(self):
        copilot, pi, path = self.tracking_sources()
        before = path.read_bytes()
        with open(str(path) + ".lock", "w") as lock:
            local_env.fcntl.flock(lock, local_env.fcntl.LOCK_EX | local_env.fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "config is busy"):
                local_env.configure_tracking(copilot, [pi], "usage")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.state / "agentsview-tracking.json").exists())

    def test_tracking_adds_direct_api_to_config_that_lacks_it(self):
        copilot, pi, path = self.tracking_sources()
        direct_api = self.direct_api_dirs()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_tracking(copilot, [pi], "usage")
        text = path.read_text().split("\n[agents.direct-api]")[0] + "\n"
        local_env.private_write(path, text, replace=True)
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_tracking(copilot, [pi], "usage")
        self.assertEqual(local_env.tomllib.loads(path.read_text())["agents"]["direct-api"]["dirs"], direct_api)

    def test_tracking_refuses_changing_existing_sources(self):
        copilot, pi, path = self.tracking_sources()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_tracking(copilot, [pi], "usage")
        before = path.read_bytes()
        metadata = (self.state / "agentsview-tracking.json").read_bytes()
        other = self.root / "other-pi-sessions"
        other.mkdir()
        with self.assertRaisesRegex(RuntimeError, "pi directories differ"):
            local_env.configure_tracking(copilot, [other], "usage")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((self.state / "agentsview-tracking.json").read_bytes(), metadata)

    def test_agentsview_environment_does_not_override_multi_directory_pi_sources(self):
        env = local_env.agentsview_environment()
        self.assertNotIn("PI_CODING_AGENT_DIR", env)
        self.assertNotIn("USAI_API_KEY", env)
        self.assertEqual(env["HOME"], str(self.state / "home"))
        self.assertEqual(env["AGENTSVIEW_TELEMETRY_ENABLED"], "0")

    def test_agentsview_command_enables_sync_only_when_tracking_is_configured(self):
        self.assertIn("--no-sync", local_env.agentsview_command())
        local_env.json_write(self.state / "agentsview-tracking.json", {})
        self.assertNotIn("--no-sync", local_env.agentsview_command())

    def test_systemd_paths_are_quoted_and_specifiers_escaped(self):
        self.assertEqual(local_env.systemd_quote('/path with spaces/100%/$name/a"b'),
                         '"/path with spaces/100%%/$$name/a\\"b"')
        with self.assertRaisesRegex(RuntimeError, "line breaks"):
            local_env.systemd_quote("/path\ninjection")

    def test_stopped_stack_status_does_not_query_forge(self):
        with patch.object(local_env, "managed_agentsview", return_value={"pid": 123}) as managed:
            with patch.object(local_env, "api") as api:
                result = local_env.status()
        self.assertEqual(result["stack"], "stopped")
        self.assertEqual(result["agentsview_service"]["pid"], 123)
        api.assert_not_called()
        managed.assert_called_once()

    def test_running_status_refreshes_independent_service_pid(self):
        local_env.json_write(self.state / "runtime/supervisor.json", {})
        saved = {"pid": 456, "external_services": {"agentsview": {"pid": 123}}}
        current = {"unit": local_env.AGENTSVIEW_UNIT, "pid": 789}
        with patch.object(local_env, "managed_agentsview", return_value=current):
            with patch.object(local_env, "supervisor", return_value=saved):
                with patch.object(local_env, "api", return_value={"projects": []}):
                    result = local_env.status()
        self.assertEqual(result["stack"], "running")
        self.assertEqual(result["supervisor"]["external_services"]["agentsview"], current)
        self.assertEqual(result["agentsview_service"], current)

    def test_managed_agentsview_refuses_another_process(self):
        local_env.json_write(self.state / "agentsview-service.json", {"unit": local_env.AGENTSVIEW_UNIT})
        with patch.object(local_env.subprocess, "run", return_value=MagicMock(
                stdout="MainPID=123\nActiveState=active\n")):
            with patch.object(local_env, "agentsview_request", return_value={
                    "pid": 456, "healthy": True, "version": "test"}):
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    local_env.managed_agentsview()

    def test_agentsview_health_uses_the_actual_ping_endpoint(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = b'{"healthy":true}'
        with patch.object(local_env, "HTTP", opener):
            self.assertTrue(local_env.agentsview_request("GET", "/ping")["healthy"])
        self.assertEqual(opener.open.call_args.args[0].full_url, "http://127.0.0.1:18080/api/ping")

    def node_executable(self):
        node = self.root / "node-runtime/bin/node"
        node.parent.mkdir(parents=True)
        node.touch()
        node.chmod(0o755)
        return node

    def test_roborev_environment_pins_node_without_credentials(self):
        node = self.node_executable()
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "USAI_API_KEY": "not-inherited"}):
            env = local_env.node_environment(node)
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(node.parent))
        self.assertNotIn("USAI_API_KEY", env)
        self.assertEqual(env["PI_CODING_AGENT_DIR"], str(self.state / "pi"))

    def test_roborev_rejects_missing_node_and_nonlocal_bindings(self):
        with self.assertRaisesRegex(RuntimeError, "missing executable Node"):
            local_env.node_environment(self.root / "missing-node")
        config = self.state / "roborev/config.toml"
        local_env.private_write(config, 'server_addr = "0.0.0.0:17373"\n', replace=True)
        with self.assertRaisesRegex(RuntimeError, "loopback"):
            local_env.validate_roborev_config()

    def test_roborev_service_installation_preserves_settings_and_records_node(self):
        node = self.node_executable()
        binary = self.root / "native-roborev"
        binary.touch()
        binary.chmod(0o755)
        config = self.state / "roborev/config.toml"
        before = config.read_bytes()
        def systemctl(command, **kwargs):
            inactive = ("is-active" in command
                        and not (self.state / "roborev-service.json").exists())
            return MagicMock(returncode=3 if inactive else 0)

        with patch.object(local_env.shutil, "which", return_value=str(node)):
            with patch.object(local_env.subprocess, "run", side_effect=systemctl) as run, \
                    patch.object(local_env, "check_ports"):
                with patch.object(local_env, "managed_roborev", return_value={"pid": 123}):
                    with contextlib.redirect_stdout(io.StringIO()):
                        local_env.install_roborev_service(binary)
                        first = (self.state / "systemd" / local_env.ROBOREV_UNIT).read_bytes()
                        local_env.install_roborev_service()
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual((self.state / "systemd" / local_env.ROBOREV_UNIT).read_bytes(), first)
        text = first.decode()
        self.assertIn(f'ExecStart="{binary}" "daemon" "run"', text)
        self.assertIn(str(node.parent), text)
        self.assertIn(f'Environment="ROBOREV_DATA_DIR={self.state / "roborev"}"', text)
        self.assertIn(f'WorkingDirectory={self.state / "home"}\n', text)
        self.assertNotIn("local_env.py", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertNotIn("USAI_API_KEY", text)
        self.assertIn(unittest.mock.call(
            ["systemctl", "--user", "enable", "--now", local_env.ROBOREV_UNIT],
            check=True, timeout=60), run.call_args_list)
        self.assertTrue((self.state / "roborev-service.json").exists())
        self.assertEqual(local_env.roborev_binary(), binary)

    def test_roborev_binary_change_refuses_active_service_without_mutation(self):
        node = self.node_executable()
        binary = self.root / "replacement-roborev"
        binary.touch()
        binary.chmod(0o755)
        marker = self.state / "roborev-service.json"
        local_env.json_write(marker, {"unit": local_env.ROBOREV_UNIT})
        before = marker.read_bytes()
        with patch.object(local_env.shutil, "which", return_value=str(node)), \
                patch.object(local_env.subprocess, "run", return_value=MagicMock(returncode=0)), \
                self.assertRaisesRegex(RuntimeError, "finish reviews and stop"):
            local_env.install_roborev_service(binary)
        self.assertEqual(marker.read_bytes(), before)
        self.assertFalse((self.state / "systemd").exists())

    def test_roborev_binary_change_preserves_unit_and_marker_after_late_start(self):
        node = self.node_executable()
        binary = self.root / "replacement-roborev"
        binary.touch()
        binary.chmod(0o755)
        marker = self.state / "roborev-service.json"
        local_env.json_write(marker, {"unit": local_env.ROBOREV_UNIT})
        before = marker.read_bytes()
        unit = self.state / "systemd" / local_env.ROBOREV_UNIT
        def systemctl(command, **kwargs):
            return MagicMock(returncode=3 if "is-active" in command else 0)
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = (
            b'{"pid":123,"ok":true,"version":"test"}')

        for previous in (None, "original unit bytes\n"):
            with self.subTest(previous=previous):
                if previous is not None:
                    local_env.private_write(unit, previous)
                with patch.object(local_env.shutil, "which", return_value=str(node)), \
                        patch.object(local_env.subprocess, "run", side_effect=systemctl) as run, \
                        patch.object(local_env, "check_ports"), \
                        patch.object(local_env, "user_service_pid", return_value=123), \
                        patch.object(local_env.os.path, "samefile", return_value=False), \
                        patch.object(local_env, "HTTP", opener), \
                        self.assertRaisesRegex(RuntimeError, "executable differs"):
                    local_env.install_roborev_service(binary)
                self.assertEqual(marker.read_bytes(), before)
                if previous is None:
                    self.assertFalse(unit.exists())
                else:
                    self.assertEqual(unit.read_text(), previous)
                self.assertEqual(run.call_args.args[0], ["systemctl", "--user", "daemon-reload"])

    def test_managed_roborev_checks_requested_executable_identity(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.side_effect = [b'{"pid":123,"ok":true,"version":"test"}', b'{"version":"test"}']
        response.status = 200
        response.headers = {"Content-Type": "text/html"}
        binary = self.root / "native-roborev"
        with patch.object(local_env, "user_service_pid", return_value=123), \
                patch.object(local_env.os.path, "samefile", return_value=True) as samefile, \
                patch.object(local_env, "HTTP", opener):
            result = local_env.managed_roborev(required=True, binary=binary)
        self.assertEqual(result["pid"], 123)
        samefile.assert_called_once_with("/proc/123/exe", binary)

    def test_managed_roborev_waits_for_daemon_before_checking_executable(self):
        # Right after systemd starts the unit, MainPID is the Python wrapper, not roborev.
        opener = MagicMock()
        opener.open.side_effect = local_env.urllib.error.URLError("refused")
        with patch.object(local_env, "user_service_pid", return_value=123), \
                patch.object(local_env.os.path, "samefile",
                             side_effect=PermissionError("/proc/123/exe")) as samefile, \
                patch.object(local_env, "HTTP", opener):
            with self.assertRaises(local_env.urllib.error.URLError):
                local_env.managed_roborev(required=True, binary=self.root / "native-roborev")
        samefile.assert_not_called()

    def test_managed_roborev_refuses_another_process(self):
        local_env.json_write(self.state / "roborev-service.json", {"unit": local_env.ROBOREV_UNIT})
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = (
            b'{"pid":456,"ok":true,"version":"test"}')
        with patch.object(local_env, "user_service_pid", return_value=123):
            with patch.object(local_env, "HTTP", opener):
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    local_env.managed_roborev()

    def test_managed_roborev_checks_database_and_web_health(self):
        local_env.json_write(self.state / "roborev-service.json", {"unit": local_env.ROBOREV_UNIT})
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.side_effect = [b'{"pid":123,"ok":true,"version":"test"}', b'{"version":"test"}']
        response.status = 200
        response.headers = {"Content-Type": "text/html; charset=utf-8"}
        with patch.object(local_env, "user_service_pid", return_value=123):
            with patch.object(local_env, "HTTP", opener):
                service = local_env.managed_roborev()
        self.assertEqual(service["pid"], 123)
        self.assertEqual([call.args[0] for call in opener.open.call_args_list[:2]], [
            "http://127.0.0.1:17373/api/ping", "http://127.0.0.1:17373/api/status",
        ])
        request = opener.open.call_args_list[2].args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:17374/reviews")
        self.assertEqual(request.get_header("Accept"), "text/html")

    def test_supervised_ports_exclude_both_independent_services(self):
        self.assertEqual(local_env.supervised_ports({}), local_env.PORTS)
        self.assertEqual(local_env.supervised_ports({"agentsview": {}}),
                         (17373, 17374, 17777, 18091))
        self.assertEqual(local_env.supervised_ports({"agentsview": {}, "roborev": {}}),
                         (17777, 18091))

    def test_stop_preserves_both_independent_services(self):
        external = {
            "agentsview": {"unit": local_env.AGENTSVIEW_UNIT},
            "roborev": {"unit": local_env.ROBOREV_UNIT},
        }
        local_env.json_write(self.state / "runtime/shutdown.json", {"ok": True})
        with patch.object(local_env, "supervisor", return_value={"pid": 123, "external_services": external}):
            with patch.object(local_env.os, "kill") as kill:
                with patch.object(local_env, "check_ports") as ports:
                    with contextlib.redirect_stdout(io.StringIO()):
                        local_env.stop()
        kill.assert_called_once_with(123, local_env.signal.SIGTERM)
        ports.assert_called_once_with((17777, 18091))

    def test_status_includes_roborev_without_starting_forge(self):
        service = {"unit": local_env.ROBOREV_UNIT, "pid": 123}
        with patch.object(local_env, "managed_services", return_value={"roborev": service}):
            with patch.object(local_env, "api") as api:
                result = local_env.status()
        self.assertEqual(result["roborev_service"], service)
        self.assertIsNone(result["agentsview_service"])
        api.assert_not_called()

    def test_forge_run_is_explicit_and_uses_current_node_when_unspecified(self):
        node = self.node_executable()
        with patch.object(local_env.shutil, "which", return_value=str(node)):
            with patch.object(local_env, "check_ports") as ports:
                with patch.object(local_env.os, "execve", side_effect=RuntimeError("exec")) as execute:
                    with self.assertRaisesRegex(RuntimeError, "exec"):
                        local_env.forge_run()
        ports.assert_called_once_with((local_env.FORGE_PORT,))
        executable, command, environment = execute.call_args.args
        self.assertEqual(executable, str(self.binary))
        self.assertEqual(command[0], str(self.binary))
        self.assertEqual(environment["PATH"].split(os.pathsep)[0], str(node.parent))
        self.assertFalse((self.state / "forge-service.json").exists())

    def test_forge_command_retains_private_config_and_disabled_sync(self):
        command = local_env.forge_command(local_env.settings())
        self.assertEqual(command[0], str(self.binary))
        self.assertIn(str(self.state / "forge/config.toml"), command)
        self.assertIn("--disable-sync", command)
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")
        local_env.private_write(self.state / "forge/config.toml", 'host = "0.0.0.0"\nport = 18091\n',
                                replace=True)
        with self.assertRaisesRegex(RuntimeError, "loopback"):
            local_env.validate_forge_config()

    def test_forge_command_enables_sync_only_with_configured_repositories(self):
        config = self.state / "forge/config.toml"
        local_env.private_write(
            config,
            config.read_text() + '\n[[repos]]\nowner = "example"\nname = "service"\n',
            replace=True,
        )
        before = config.read_bytes()
        command = local_env.forge_command(local_env.settings())
        self.assertNotIn("--disable-sync", command)
        self.assertIn(str(config), command)
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")
        self.assertEqual(config.read_bytes(), before)

    def test_status_reports_explicit_forge_without_claiming_service_management(self):
        forge = {"managed": False, "version": "test", "revision": "commit"}
        local_env.forge_probe.return_value = forge
        with patch.object(local_env, "api", return_value={"projects": []}) as api:
            result = local_env.status()
        self.assertEqual(result["forge"], forge)
        self.assertEqual(result["projects"], {"projects": []})
        api.assert_called_once_with("GET", "/projects")

    def test_all_persistent_services_leave_no_supervised_ports(self):
        self.assertEqual(local_env.supervised_ports(dict.fromkeys(local_env.SERVICE_PORTS)), ())

    def test_forge_service_installation_preserves_state_and_pins_node(self):
        node = self.node_executable()
        config = self.state / "forge/config.toml"
        database = self.state / "forge/forge.db"
        database.write_bytes(b"persistent-workspace-fixture")
        before = config.read_bytes()
        with patch.object(local_env.shutil, "which", return_value=str(node)):
            with patch.object(local_env.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
                with patch.object(local_env, "managed_forge", return_value={"pid": 123}):
                    with contextlib.redirect_stdout(io.StringIO()):
                        local_env.install_forge_service()
                        first = (self.state / "systemd" / local_env.FORGE_UNIT).read_bytes()
                        local_env.install_forge_service()
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(database.read_bytes(), b"persistent-workspace-fixture")
        self.assertEqual((self.state / "systemd" / local_env.FORGE_UNIT).read_bytes(), first)
        self.assertIn('"forge-run" "--node-executable" ' + local_env.systemd_quote(node), first.decode())
        self.assertIn(local_env.systemd_quote(local_env.RUNTIME_ROOT / "scripts/local_env.py"),
                      first.decode())
        if local_env.RUNTIME_ROOT != local_env.ROOT:
            self.assertNotIn(local_env.systemd_quote(local_env.ROOT / "scripts/local_env.py"),
                             first.decode())
        self.assertIn("WantedBy=default.target", first.decode())
        self.assertNotIn("USAI_API_KEY", first.decode())
        self.assertIn(unittest.mock.call(
            ["systemctl", "--user", "enable", "--now", local_env.FORGE_UNIT],
            check=True, timeout=60), run.call_args_list)
        self.assertEqual(json.loads((self.state / "forge-service.json").read_text()),
                         {"unit": local_env.FORGE_UNIT})

    def forge_runtime(self, **overrides):
        runtime = {"pid": 123, "service": "kenn-forge", "version": "test",
                   "address": "127.0.0.1:18091",
                   "metadata": {"data_dir": str(self.state / "forge"),
                                "config_path": str(self.state / "forge/config.toml")}}
        local_env.json_write(self.state / "forge/daemon.123.json",
                             {**runtime, **overrides}, replace=True)

    def forge_opener(self, **overrides):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps(
            {"status": "ok", "version": "test", "revision": "commit", **overrides}).encode()
        response.status = 200
        response.headers = {"Content-Type": "text/html; charset=utf-8"}
        return opener

    def test_managed_forge_checks_runtime_health_and_dashboard(self):
        self.forge_runtime()
        opener = self.forge_opener()
        with patch.object(local_env, "user_service_pid", return_value=123):
            with patch.object(local_env, "HTTP", opener):
                service = local_env.managed_forge(required=True)
        self.assertEqual(service, {"unit": local_env.FORGE_UNIT, "pid": 123,
                                   "version": "test", "revision": "commit"})
        urls = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual([getattr(url, "full_url", url) for url in urls], [
            "http://127.0.0.1:18091/healthz", "http://127.0.0.1:18091/",
        ])

    def test_managed_forge_requires_marker_unless_installing(self):
        with patch.object(local_env, "user_service_pid") as pid:
            self.assertIsNone(local_env.managed_forge())
        pid.assert_not_called()

    def test_managed_forge_rejects_wrong_runtime_identity(self):
        for key, value in (("pid", 456), ("service", "other"), ("address", "0.0.0.0:18091"),
                           ("metadata", {"data_dir": "/other", "config_path": "/other/config"})):
            with self.subTest(key=key):
                self.forge_runtime(**{key: value})
                with patch.object(local_env, "user_service_pid", return_value=123):
                    with self.assertRaisesRegex(RuntimeError, "runtime identity"):
                        local_env.managed_forge(required=True)

    def test_managed_forge_rejects_invalid_health_and_dashboard(self):
        self.forge_runtime()
        with patch.object(local_env, "user_service_pid", return_value=123):
            for key, value in (("status", "error"), ("version", "other"), ("revision", "")):
                with self.subTest(key=key):
                    with patch.object(local_env, "HTTP", self.forge_opener(**{key: value})):
                        with self.assertRaisesRegex(RuntimeError, "database health"):
                            local_env.managed_forge(required=True)
            opener = self.forge_opener()
            opener.open.return_value.__enter__.return_value.headers = {"Content-Type": "application/json"}
            with patch.object(local_env, "HTTP", opener):
                with self.assertRaisesRegex(RuntimeError, "dashboard"):
                    local_env.managed_forge(required=True)

    def test_status_reports_managed_forge_without_unmanaged_probe(self):
        service = {"unit": local_env.FORGE_UNIT, "pid": 123, "version": "test", "revision": "commit"}
        with patch.object(local_env, "managed_services", return_value={"forge": service}):
            with patch.object(local_env, "api", return_value={"projects": []}):
                result = local_env.status()
        self.assertEqual(result["forge_service"], service)
        self.assertEqual(result["forge"], {"managed": True, **service})
        local_env.forge_probe.assert_not_called()

    def test_supervisor_launches_and_stops_only_unmanaged_forge(self):
        self.stub_service_binaries()
        external = {name: {"unit": name + ".service", "pid": 123}
                    for name in ("kata", "roborev", "agentsview")}
        process = MagicMock(pid=456)
        process.poll.return_value = None
        with patch.object(local_env, "managed_services", return_value=external), \
                patch.object(local_env, "check_ports") as ports, \
                patch.object(local_env, "HTTP", self.forge_opener()), \
                patch.object(local_env.subprocess, "Popen", return_value=process) as start, \
                patch.object(local_env.time, "sleep", side_effect=SystemExit(0)), \
                patch.object(local_env.signal, "signal"), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                local_env.serve()
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0], local_env.forge_command(local_env.settings()))
        self.assertEqual(ports.call_args_list, [
            unittest.mock.call((18091,)), unittest.mock.call((18091,)),
        ])
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=15)
        self.assertFalse((self.state / "runtime/supervisor.json").exists())

    def stub_service_binaries(self):
        """Point RUNTIME_ROOT at stubs for the built Kata and roborev binaries (absent on a fresh clone)."""
        runtime = self.root / "runtime-root"
        for relative in ("kata/kata", "roborev/bin/roborev"):
            path = runtime / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\nexit 0\n")
            path.chmod(0o755)
        patcher = patch.object(local_env, "RUNTIME_ROOT", runtime)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_kata_service_installation_preserves_profile_and_is_repeatable(self):
        self.stub_service_binaries()
        config = self.state / "kata/config.toml"
        database = self.state / "kata/kata.db"
        database.write_bytes(b"persistent-task-fixture")
        before = config.read_bytes()
        with patch.object(local_env.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
            with patch.object(local_env, "managed_kata", return_value={"pid": 123}):
                with contextlib.redirect_stdout(io.StringIO()):
                    local_env.install_kata_service()
                    first = (self.state / "systemd" / local_env.KATA_UNIT).read_bytes()
                    local_env.install_kata_service()
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(database.read_bytes(), b"persistent-task-fixture")
        self.assertEqual((self.state / "systemd" / local_env.KATA_UNIT).read_bytes(), first)
        self.assertIn('ExecStart="/usr/bin/env" "-i"', first.decode())
        self.assertIn(f'"KATA_HOME={self.state / "kata"}"', first.decode())
        self.assertIn(f'"KATA_DSN={database}"', first.decode())
        self.assertIn('"KATA_DB="', first.decode())
        self.assertIn(f'"{local_env.RUNTIME_ROOT / "kata/kata"}" "daemon" "start"', first.decode())
        self.assertNotIn("Environment=", first.decode())
        self.assertNotIn("local_env.py", first.decode())
        self.assertIn("WantedBy=default.target", first.decode())
        self.assertNotIn("USAI_API_KEY", first.decode())
        self.assertIn(unittest.mock.call(
            ["systemctl", "--user", "enable", "--now", local_env.KATA_UNIT],
            check=True, timeout=60), run.call_args_list)
        self.assertEqual(json.loads((self.state / "kata-service.json").read_text()),
                         {"unit": local_env.KATA_UNIT})

    def test_supervisor_pins_only_kata_storage(self):
        self.stub_service_binaries()
        external = {name: {"unit": name + ".service", "pid": 123}
                    for name in ("forge", "roborev", "agentsview")}
        process = MagicMock(pid=456)
        process.poll.return_value = None
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(
            {"ok": True, "version": "test"},
        ).encode()
        with patch.dict(os.environ, {"KATA_DSN": "/other/dsn.db", "KATA_DB": "/other/legacy.db"}), \
                patch.object(local_env, "managed_services", return_value=external), \
                patch.object(local_env, "check_ports"), \
                patch.object(local_env, "HTTP", opener), \
                patch.object(local_env.subprocess, "Popen", return_value=process) as start, \
                patch.object(local_env.time, "sleep", side_effect=SystemExit(0)), \
                patch.object(local_env.signal, "signal"), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                local_env.serve()
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0], local_env.kata_command())
        env = start.call_args.kwargs["env"]
        self.assertEqual(env["KATA_DSN"], str(self.state / "kata/kata.db"))
        self.assertEqual(env["KATA_DB"], "")
        self.assertNotIn("KATA_DSN", local_env.base_environment())
        self.assertNotIn("KATA_DB", local_env.base_environment())
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=15)

    def test_kata_service_command_does_not_inherit_kata_overrides(self):
        probe = self.root / "environment_probe.py"
        probe.write_text("import json, os\nprint(json.dumps(dict(os.environ)))\n")
        with patch.object(local_env, "kata_command", return_value=[sys.executable, str(probe)]), \
                patch.dict(os.environ, {
                    "KATA_AUTH_TOKEN": "synthetic-token",
                    "KATA_AUTH_TOKEN_FILE": "/synthetic/token",
                    "KATA_DSN": "/other/database",
                    "KATA_DB": "/other/legacy.db",
                    "KATA_SERVER": "https://daemon.example",
                    "KATA_TRUST_PRIVATE_NETWORK": "1",
                }):
            command = local_env.kata_service_command()
            result = subprocess.run(
                command, check=True, capture_output=True, text=True, env=os.environ.copy(),
            )

        service_environment = json.loads(result.stdout)
        self.assertEqual(service_environment["KATA_HOME"], str(self.state / "kata"))
        self.assertEqual(service_environment["KATA_DSN"], str(self.state / "kata/kata.db"))
        self.assertEqual(service_environment["KATA_DB"], "")
        self.assertNotIn("KATA_AUTH_TOKEN", service_environment)
        self.assertNotIn("KATA_AUTH_TOKEN_FILE", service_environment)
        self.assertNotIn("KATA_SERVER", service_environment)
        self.assertNotIn("KATA_TRUST_PRIVATE_NETWORK", service_environment)

    def test_kata_rejects_nonlocal_or_separate_web_bindings_and_missing_binary(self):
        for content in ('listen = "0.0.0.0:17777"\n',
                        'listen = "127.0.0.1:17777"\n[web]\nlisten = "0.0.0.0:17778"\n'):
            local_env.private_write(self.state / "kata/config.toml", content, replace=True)
            with self.assertRaisesRegex(RuntimeError, "loopback"):
                local_env.validate_kata_config()
        with patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "missing executable Kata"):
                local_env.kata_command()

    def kata_opener(self, *, pid=123, health=None):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.side_effect = [
            json.dumps({"pid": pid, "service": "kata", "ok": True, "version": "test"}).encode(),
            json.dumps(health if health is not None else {
                "ok": True, "version": "test", "schema_version": 30,
                "api_schema_version": "0.24.0", "db_path": str(self.state / "kata/kata.db"),
            }).encode(),
        ]
        response.status = 200
        response.headers = {"Content-Type": "text/html; charset=utf-8"}
        return opener

    def test_managed_kata_checks_service_database_and_html_readiness(self):
        opener = self.kata_opener()
        with patch.object(local_env, "user_service_pid", return_value=123):
            with patch.object(local_env, "HTTP", opener):
                result = local_env.managed_kata(required=True)
        self.assertEqual(result, {"unit": local_env.KATA_UNIT, "pid": 123,
                                 "version": "test", "schema_version": 30,
                                 "api_schema_version": "0.24.0"})
        self.assertEqual([call.args[0] for call in opener.open.call_args_list[:2]], [
            "http://127.0.0.1:17777/api/v1/ping", "http://127.0.0.1:17777/api/v1/health",
        ])
        request = opener.open.call_args_list[2].args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:17777/kata")
        self.assertEqual(request.get_header("Accept"), "text/html")

    def test_managed_kata_requires_ownership_marker_unless_installing(self):
        with patch.object(local_env, "user_service_pid") as pid:
            self.assertIsNone(local_env.managed_kata())
        pid.assert_not_called()

    def test_managed_kata_rejects_another_process(self):
        with patch.object(local_env, "user_service_pid", return_value=123):
            with patch.object(local_env, "HTTP", self.kata_opener(pid=456)):
                with self.assertRaisesRegex(RuntimeError, "managed user service"):
                    local_env.managed_kata(required=True)

    def test_managed_kata_rejects_wrong_database_and_invalid_health(self):
        good = {"ok": True, "version": "test", "schema_version": 30,
                "api_schema_version": "0.24.0", "db_path": str(self.state / "kata/kata.db")}
        for key, value in (("db_path", "/wrong/kata.db"), ("schema_version", 0),
                           ("schema_version", True), ("api_schema_version", ""),
                           ("version", "other"), ("ok", False)):
            with self.subTest(key=key, value=value):
                with patch.object(local_env, "user_service_pid", return_value=123):
                    with patch.object(local_env, "HTTP", self.kata_opener(health={**good, key: value})):
                        with self.assertRaisesRegex(RuntimeError, "private profile"):
                            local_env.managed_kata(required=True)

    def test_all_four_independent_services_leave_no_supervised_ports(self):
        self.assertEqual(local_env.supervised_ports(dict.fromkeys(local_env.SERVICE_PORTS)), ())

    def test_stopped_supervisor_status_still_reports_kata(self):
        service = {"unit": local_env.KATA_UNIT, "pid": 123}
        with patch.object(local_env, "managed_services", return_value={"kata": service}):
            with patch.object(local_env, "api") as api:
                result = local_env.status()
        self.assertEqual(result["stack"], "stopped")
        self.assertEqual(result["kata_service"], service)
        api.assert_not_called()

    def test_supervisor_without_owned_children_cleans_up_and_keeps_services(self):
        self.stub_service_binaries()
        external = {name: {"unit": name + ".service", "pid": 123}
                    for name in local_env.SERVICE_PORTS}
        with patch.object(local_env, "managed_services", return_value=external):
            with patch.object(local_env, "check_ports") as ports:
                with patch.object(local_env, "register_project"):
                    with patch.object(local_env.subprocess, "Popen") as start:
                        with patch.object(local_env.time, "sleep", side_effect=SystemExit(0)):
                            with patch.object(local_env.signal, "signal"):
                                with contextlib.redirect_stdout(io.StringIO()):
                                    with self.assertRaises(SystemExit):
                                        local_env.serve()
        start.assert_not_called()
        self.assertEqual(ports.call_args_list, [unittest.mock.call(()), unittest.mock.call(())])
        self.assertFalse((self.state / "runtime/supervisor.json").exists())
        self.assertEqual(json.loads((self.state / "runtime/shutdown.json").read_text()),
                         {"ok": True, "errors": []})

    def test_stop_preserves_all_independent_services(self):
        external = {name: {"unit": name + ".service"} for name in local_env.SERVICE_PORTS}
        local_env.json_write(self.state / "runtime/shutdown.json", {"ok": True})
        with patch.object(local_env, "supervisor", return_value={"pid": 123, "external_services": external}):
            with patch.object(local_env.os, "kill") as kill:
                with patch.object(local_env, "check_ports") as ports:
                    with contextlib.redirect_stdout(io.StringIO()):
                        local_env.stop()
        kill.assert_called_once_with(123, local_env.signal.SIGTERM)
        ports.assert_called_once_with(())

    def test_github_cli_uses_private_profile_without_inherited_tokens(self):
        with patch.object(Path, "is_file", return_value=True):
            with patch.object(local_env.os, "access", return_value=True):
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

    def test_service_readiness_waits_for_runtime_record(self):
        readiness = MagicMock(side_effect=[FileNotFoundError("not published yet"), {"pid": 123}])
        with patch.object(local_env.subprocess, "run", return_value=MagicMock(returncode=3)):
            with patch.object(local_env, "check_ports"), patch.object(local_env.time, "sleep"):
                local_env.install_user_service(local_env.AGENTSVIEW_UNIT, "agentsview-run", "test",
                                               (18080,), readiness)
        self.assertEqual(readiness.call_count, 2)

    def test_configure_provider_populates_usai_chat_models_and_excludes_embeddings(self):
        local_env.json_write(
            self.state / "usai-models.json",
            {
                "base_url": "https://usai.example.test/v1",
                "fetched_at": "2026-04-16T00:00:00+00:00",
                "models": [*local_env.USAI_CHAT_MODELS, "cohere-v4", "cohere_english_v3",
                           "text-embedding-005"],
            },
            replace=True,
        )
        local_env.configure_provider(
            "https://usai.example.test/v1",
            "claude-opus-5",
            "openai-completions",
        )
        models = json.loads((self.state / "pi/models.json").read_text())
        entries = models["providers"]["usai"]["models"]
        ids = {entry["id"] for entry in entries}
        for chat_model in local_env.USAI_CHAT_MODELS:
            self.assertIn(chat_model, ids)
        for embedding_model in ("cohere-v4", "cohere_english_v3", "text-embedding-005"):
            self.assertNotIn(embedding_model, ids)
        for entry in entries:
            self.assertEqual(entry["compat"].get("supportsDeveloperRole"), False)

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
        for model_id in ("claude-opus-5.5", "claude-opus-5", "claude-sonnet-5.5", "claude-haiku-5.5"):
            self.assertEqual(entries[model_id]["contextWindow"], 400_000)
            self.assertEqual(entries[model_id]["maxTokens"], 32_000)
        self.assertEqual(entries["gemini-4-argon"]["contextWindow"], 200_000)
        self.assertEqual(entries["gemini-4-argon"]["maxTokens"], 32_000)
        for model_id in ("gpt-6.1-sol-latest-guardrails-defaultv2",
                         "gpt-5.6-sol-latest-guardrails-defaultv2"):
            self.assertEqual(entries[model_id]["contextWindow"], 272_000)
            self.assertEqual(entries[model_id]["maxTokens"], 32_000)
        self.assertNotIn("contextWindow", entries["llama_4_maverick"])
        self.assertNotIn("maxTokens", entries["llama_4_maverick"])

    def save_catalog(self, limits):
        local_env.save_usai_catalog("https://usai.example.test/v1", sorted(limits), limits)

    def test_catalog_discovery_extracts_advertised_limits_and_keeps_models_list(self):
        self.key()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({"data": [
            {"id": "a", "context_window": 300000, "max_output_tokens": 8000},
            {"id": "b", "context_length": 100000, "output_token_limit": 4000},
            {"id": "c", "max_input_tokens": 90000, "max_completion_tokens": 2000},
            {"id": "d", "input_token_limit": 70000},
            {"id": "e", "top_provider": {"context_length": 60000, "max_completion_tokens": 1000}},
            {"id": "f", "context_window": "big", "max_output_tokens": True},
            {"id": "g"},
        ]}).encode()
        with patch.object(local_env.urllib.request, "build_opener", return_value=opener), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.list_models("https://usai.example.test/v1")
        saved = json.loads((self.state / "usai-models.json").read_text())
        self.assertEqual(saved["models"], list("abcdefg"))
        self.assertEqual(saved["model_limits"], {
            "a": {"contextWindow": 300000, "maxTokens": 8000},
            "b": {"contextWindow": 100000, "maxTokens": 4000},
            "c": {"contextWindow": 90000, "maxTokens": 2000},
            "d": {"contextWindow": 70000},
            "e": {"contextWindow": 60000, "maxTokens": 1000},
        })

    def test_resolve_model_limits_precedence(self):
        resolve = local_env.resolve_model_limits
        self.assertEqual(resolve("gemini-4-argon", {}), {"contextWindow": 200_000, "maxTokens": 32_000})
        self.assertEqual(resolve("claude-sonnet-5.5", {}), {"contextWindow": 400_000, "maxTokens": 32_000})
        self.assertEqual(resolve("gpt-6.1-sol-latest-guardrails-defaultv2", {}),
                         {"contextWindow": 272_000, "maxTokens": 32_000})
        # Advertised limits clamp the operational cap; the cap clamps a larger advertised window.
        self.assertEqual(resolve("gemini-4-argon", {"gemini-4-argon": {"contextWindow": 120_000, "maxTokens": 8_000}}),
                         {"contextWindow": 120_000, "maxTokens": 8_000})
        self.assertEqual(resolve("gemini-4-argon", {"gemini-4-argon": {"contextWindow": 1_000_000, "maxTokens": 64_000}}),
                         {"contextWindow": 200_000, "maxTokens": 32_000})
        # Without an operational cap the advertised window applies; no window means Pi's defaults.
        self.assertEqual(resolve("llama_4_maverick", {"llama_4_maverick": {"contextWindow": 131_072}}),
                         {"contextWindow": 131_072, "maxTokens": 16_000})
        self.assertEqual(resolve("llama_4_maverick", {"llama_4_maverick": {"contextWindow": 8_000, "maxTokens": 9_000}}),
                         {"contextWindow": 8_000, "maxTokens": 4_000})
        self.assertEqual(resolve("llama_4_maverick", {}), {})
        # An advertised output cap alone still bounds output; Pi keeps its default window.
        self.assertEqual(resolve("llama_4_maverick", {"llama_4_maverick": {"maxTokens": 4_000}}),
                         {"maxTokens": 4_000})

    def test_resolve_model_limits_reads_the_saved_catalog(self):
        self.assertEqual(local_env.resolve_model_limits("llama_4_maverick"), {})
        self.save_catalog({"llama_4_maverick": {"contextWindow": 131_072, "maxTokens": 8_000}})
        self.assertEqual(local_env.resolve_model_limits("llama_4_maverick"),
                         {"contextWindow": 131_072, "maxTokens": 8_000})
        local_env.json_write(self.state / "usai-models.json", {"models": ["x"]}, replace=True)
        self.assertEqual(local_env.resolve_model_limits("llama_4_maverick"), {})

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
        self.assertEqual(agents["pi-sonnet"]["label"], "Pi (Sonnet)")
        self.assertEqual(agents["pi-sonnet"]["command"], [wrapper])
        self.assertEqual(agents["pi-argon"]["label"], "Pi (Gemini 4 Argon)")
        self.assertEqual(agents["pi-argon"]["command"], [wrapper, "--model", "gemini-4-argon"])
        for key in ("pi", "claude", "codex", "gemini", "opencode", "aider"):
            self.assertEqual(agents[key], {"key": key, "enabled": False})
        self.assertEqual(agents["pi-sonnet"]["env"], {
            "KENN_FORGE_TARGET_KEY": "pi-sonnet", "ENGINEER_MODEL": "claude-sonnet-5.5",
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
        self.assertEqual(agents["pi-sonnet"]["label"], "Pi (Sonnet)")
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
        with patch.object(local_env, "ROOT", local_env.RUNTIME_ROOT), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
        config, agents = self.forge_agents()
        self.assertEqual(config["repos"], [{"owner": "gsa", "name": "r"}])
        self.assertEqual(agents["pi-sonnet"]["label"], "Pi (Sonnet)")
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
                roborev_cfg = local_env.tomllib.loads((self.state / "roborev/config.toml").read_text())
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
        roborev_cfg = local_env.tomllib.loads((self.state / "roborev/config.toml").read_text())
        self.assertNotIn("default_model", roborev_cfg)
        self.assertNotIn("review_model", roborev_cfg)
        local_env.validate_roborev_config()
        with self.assertRaisesRegex(RuntimeError, "saved USAi model"):
            local_env.pi_launch(["--model", "gpt-6.1-sol-latest-guardrails-defaultv2"])

    def test_every_hardcoded_chat_model_has_a_family_and_llama_is_not_adversarial(self):
        for model in local_env.USAI_CHAT_MODELS:
            with self.subTest(model=model):
                self.assertIsNotNone(local_env.usai_model_family(model))
        self.assertEqual(local_env.usai_model_family("llama_4_maverick"), "llama")
        self.assertNotIn("llama", local_env.ADVERSARIAL_MODEL_FAMILIES)
        self.assertTrue(local_env.USAI_EMBEDDING_MODELS.isdisjoint(local_env.USAI_CHAT_MODELS))

    def test_model_discovery_flags_models_without_a_known_family(self):
        self.key()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({
            "data": [{"id": "claude-opus-5"}, {"id": "mistral-9"}, {"id": "cohere-v4"}],
        }).encode()
        output = io.StringIO()
        with patch.object(local_env.urllib.request, "build_opener", return_value=opener):
            with contextlib.redirect_stdout(output):
                local_env.list_models("https://usai.example.test/v1")
        self.assertIn("WARN unclassified models", output.getvalue())
        self.assertIn("mistral-9", output.getvalue().split("WARN")[1])
        self.assertNotIn("cohere-v4", output.getvalue().split("WARN")[1])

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


class SharedHelperTests(unittest.TestCase):
    """Helpers that replaced copies of the service, probe and CLI code (the_engineer#dnmd)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_loopback_builds_every_local_url_and_address(self):
        self.assertEqual(local_env.loopback(1234), "http://127.0.0.1:1234")
        self.assertEqual(local_env.loopback(1234, "/api/ping"), "http://127.0.0.1:1234/api/ping")
        self.assertEqual(local_env.loopback_address(1234), "127.0.0.1:1234")

    def test_require_executable_accepts_only_executable_regular_files(self):
        tool = self.root / "tool"
        tool.write_text("#!/bin/sh\n")
        self.assertFalse(local_env.is_executable_file(tool))
        with self.assertRaisesRegex(RuntimeError, "needs a tool"):
            local_env.require_executable(tool, "needs a tool")
        tool.chmod(0o755)
        self.assertTrue(local_env.is_executable_file(tool))
        self.assertEqual(local_env.require_executable(tool, "needs a tool"), tool)
        self.assertFalse(local_env.is_executable_file(self.root))
        with self.assertRaises(RuntimeError):
            local_env.require_executable(self.root / "absent", "needs a tool")

    def test_get_json_reads_one_loopback_document(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'
        with patch.object(local_env, "HTTP", opener):
            self.assertEqual(local_env.get_json("http://127.0.0.1:1/x", timeout=5), {"ok": True})
        opener.open.assert_called_once_with("http://127.0.0.1:1/x", timeout=5)

    def test_require_html_checks_status_and_content_type(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status, response.headers = 200, {"Content-Type": "text/html; charset=utf-8"}
        with patch.object(local_env, "HTTP", opener):
            local_env.require_html("http://127.0.0.1:1/", "dashboard is not healthy")
            response.headers = {"Content-Type": "application/json"}
            with self.assertRaisesRegex(RuntimeError, "dashboard is not healthy"):
                local_env.require_html("http://127.0.0.1:1/", "dashboard is not healthy")
            response.status, response.headers = 500, {"Content-Type": "text/html"}
            with self.assertRaisesRegex(RuntimeError, "dashboard is not healthy"):
                local_env.require_html("http://127.0.0.1:1/", "dashboard is not healthy")

    def test_resolve_node_prefers_the_explicit_path_and_otherwise_uses_path(self):
        explicit = self.root / "node"
        explicit.touch()
        self.assertEqual(local_env.resolve_node("no node", explicit), explicit.resolve())
        with patch.object(local_env.shutil, "which", return_value=str(explicit)):
            self.assertEqual(local_env.resolve_node("no node"), explicit.resolve())
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(local_env.resolve_node("no node", Path("~/node")), explicit.resolve())
        with patch.object(local_env.shutil, "which", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "no node here"):
            local_env.resolve_node("no node here")

    def test_managed_service_dispatches_by_name_to_the_current_function(self):
        for name in ("agentsview", "roborev", "kata", "forge"):
            with patch.object(local_env, f"managed_{name}", return_value={"name": name}) as managed:
                self.assertEqual(local_env.managed_service(name, required=True), {"name": name})
            managed.assert_called_once_with(required=True)
        with self.assertRaises(KeyError):
            local_env.managed_service("unknown")

    def test_stop_process_terminates_and_reports_whether_it_had_to_kill(self):
        polite = subprocess.Popen(["sleep", "30"])
        stubborn = subprocess.Popen(
            ["sh", "-c", "trap '' TERM; echo ready; while :; do sleep 1; done"], stdout=subprocess.PIPE)
        stubborn.stdout.readline()
        self.addCleanup(stubborn.stdout.close)
        self.assertFalse(local_env.stop_process(polite, timeout=5))
        self.assertTrue(local_env.stop_process(stubborn, timeout=0.5))
        self.assertIsNotNone(polite.poll())
        self.assertIsNotNone(stubborn.poll())
        self.assertFalse(local_env.stop_process(polite))

    def test_check_ports_reports_an_occupied_port(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with self.assertRaises(OSError):
                local_env.check_ports((listener.getsockname()[1],))

    def test_roborev_jobs_follow_pages_lazily_with_the_query(self):
        pages = {None: {"jobs": [{"id": 1}], "has_more": True, "next_cursor": "c1"},
                 "c1": {"jobs": [{"id": 2}], "has_more": False}}
        paths = []

        def get(service, path, headers=None):
            paths.append((service, path))
            cursor = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("cursor")
            return pages[cursor[0] if cursor else None]

        with patch.object(local_env, "handoff_get", get):
            jobs = local_env.roborev_jobs(branch="feature/x")
            self.assertEqual(next(jobs)["id"], 1)
            self.assertEqual(len(paths), 1)
            self.assertEqual([job["id"] for job in jobs], [2])
        self.assertTrue(all(service == "roborev" for service, _ in paths))
        self.assertIn("branch=feature%2Fx", paths[0][1])
        self.assertIn("limit=200", paths[0][1])
        self.assertIn("cursor=c1", paths[1][1])

    def test_override_facts_come_from_one_parser(self):
        override = self.root / "AGENTS.override.md"
        override.write_text("# Forge\n- Workspace ID: 0ab12f\n\n## Source Item\n- Source kind: Kata task\n"
                            "- Qualified ID: demo#ab12\n\n## Next\n- Qualified ID: other#zz99\n")
        self.assertEqual(local_env.forge_override(self.root),
                         {"workspace": "0ab12f", "kata_ref": "demo#ab12"})
        self.assertEqual(local_env.forge_kata_ref(self.root), "demo#ab12")
        override.write_text("## Source Item\n- Source kind: Pull request\n- Qualified ID: demo#ab12\n")
        self.assertEqual(local_env.forge_override(self.root), {"workspace": "", "kata_ref": ""})
        override.unlink()
        self.assertEqual(local_env.forge_override(self.root), {"workspace": "", "kata_ref": ""})


class CommandTableTests(unittest.TestCase):
    """The CLI is one table: every command keeps its name, order, help and exit status."""

    COMMANDS = ("setup", "run", "stop", "status", "accept", "verify-pi-policy", "verify-handoff",
                "set-key", "configure-agentsview-pricing", "configure-private-pi-tracking",
                "configure-tracking", "install-agentsview-service", "agentsview-run",
                "install-roborev-service", "install-pi-extensions", "roborev-run",
                "install-forge-service", "forge-run", "install-kata-service", "list-models",
                "configure-provider", "register", "init-repo", "configure-librarian")

    def test_commands_keep_their_names_and_order(self):
        self.assertEqual(tuple(command[0] for command in local_env.COMMANDS), self.COMMANDS)

    def test_every_command_has_help_and_exits_cleanly_on_dash_h(self):
        for name in self.COMMANDS:
            with self.subTest(name), patch.object(sys, "argv", ["local_env.py", name, "--help"]), \
                    contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as exit:
                local_env.main()
            self.assertEqual(exit.exception.code, 0)
            self.assertRegex(out.getvalue(), rf"^usage: .* {name} \[-h\]")

    def test_failing_checks_exit_one_and_clean_runs_exit_zero(self):
        for name, target, argv in (("accept", "accept", ["accept"]),
                                   ("verify-pi-policy", "verify_pi_policy", ["verify-pi-policy"]),
                                   ("verify-handoff", "verify_handoff", ["verify-handoff", "ws1"])):
            for failures, status in (([], 0), (["check"], 1)):
                with self.subTest(name, failures=failures), \
                        patch.object(local_env, target, return_value=failures), \
                        patch.object(sys, "argv", ["local_env.py", *argv]):
                    self.assertEqual(local_env.main(), status)

    def test_errors_print_and_exit_one(self):
        with patch.object(local_env, "stop", side_effect=RuntimeError("boom")), \
                patch.object(sys, "argv", ["local_env.py", "stop"]), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(local_env.main(), 1)
        self.assertEqual(err.getvalue(), "ERROR: boom\n")

    def test_dispatch_passes_parsed_options_to_the_handler(self):
        with patch.object(local_env, "configure_tracking") as tracking, \
                patch.object(sys, "argv", ["local_env.py", "configure-tracking", "--copilot-dir", "/c",
                                           "--pi-dir", "/p1", "--pi-dir", "/p2",
                                           "--archive-content", "usage"]):
            self.assertEqual(local_env.main(), 0)
        tracking.assert_called_once_with(Path("/c"), [Path("/p1"), Path("/p2")], "usage")


class AcceptanceTests(unittest.TestCase):
    setUp = LocalEnvironmentTests.setUp
    provider = LocalEnvironmentTests.provider
    key = LocalEnvironmentTests.key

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
        patch.object(local_env, "accept_command_output", side_effect=lambda command: {
            "submodule": " abc forge (v1)\n abc kata (v1)\n",
            "mcp": mcp}[command]).start()
        patch.object(local_env, "accept_binaries", return_value=[]).start()
        for name in ("managed_kata", "managed_agentsview", "managed_roborev", "managed_forge"):
            patch.object(local_env, name, return_value={"pid": 1}).start()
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
        patch.object(local_env, "managed_forge", side_effect=RuntimeError("not active")).start()
        patch.object(local_env, "accept_command_output", side_effect=lambda command: {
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
            patch.object(local_env, name, side_effect=RuntimeError("not installed")).start()
        patch.object(local_env, "accept_command_output", side_effect=lambda command: {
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
        with patch.object(local_env, "api", return_value={"projects": []}):
            failures, _ = self.run_accept(home, [repo])
        self.assertEqual(failures, [f"repo:{repo.resolve()}"])
        hook = repo / ".git/hooks/post-commit"
        hook.write_text("#!/bin/sh\nroborev post-commit\n")
        registered = {"projects": [{"local_path": str(repo)}]}
        with patch.object(local_env, "api", return_value=registered):
            failures, _ = self.run_accept(home, [repo])
        self.assertEqual(failures, [f"repo:{repo.resolve()}"])
        hook.chmod(0o755)
        with patch.object(local_env, "api", return_value=registered):
            failures, output = self.run_accept(home, [repo])
        self.assertEqual(failures, [f"repo:{repo.resolve()}"])
        self.assertIn("protected-branch push guard missing", output)
        self.assertIn(f"init-repo {repo.resolve()}", output)
        local_env.repo_init_module().install_guard(repo)
        with patch.object(local_env, "api", return_value=registered):
            failures, output = self.run_accept(home, [repo])
        self.assertEqual(failures, [], output)

    def test_init_repo_command_passes_options_and_propagates_the_exit_status(self):
        repo = self.root / "repo"
        for status in (0, 1):
            with patch.object(local_env, "init_repo", return_value=status) as init, \
                    patch.object(sys, "argv", ["local_env.py", "init-repo", str(repo), "--project", "demo",
                                               "--skip-kata", "--remove-guard"]):
                self.assertEqual(local_env.main(), status)
            init.assert_called_once_with(repo, project="demo", skip_kata=True, remove_guard=True)

    def test_init_repo_registers_through_forge_and_degrades_when_forge_is_down(self):
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        services = local_env.init_repo_services()
        with patch.object(local_env, "forge_probe", return_value=None), \
                self.assertRaises(local_env.repo_init_module().ServiceUnavailable):
            services.register(repo.resolve())
        with patch.object(local_env, "forge_probe", return_value={"version": "1"}), \
                patch.object(local_env, "api", return_value={"projects": [{"local_path": str(repo)}]}):
            self.assertEqual(services.register(repo.resolve())[0], "SKIP")
        with patch.object(local_env, "forge_probe", return_value={"version": "1"}), \
                patch.object(local_env, "api", return_value={"projects": []}), \
                patch.object(local_env, "register_project") as register:
            self.assertEqual(services.register(repo.resolve())[0], "OK")
        register.assert_called_once_with(repo.resolve())

    def test_init_repo_runs_native_roborev_and_kata_in_the_managed_environment(self):
        repo = self.root / "repo"
        repo.mkdir()
        binary = self.root / "roborev"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        services = local_env.init_repo_services()
        done = MagicMock(returncode=0, stdout="", stderr="")
        with patch.object(local_env, "roborev_binary", return_value=binary), \
                patch.object(local_env.subprocess, "run", return_value=done) as run:
            services.roborev_init(repo)
        self.assertEqual(run.call_args.args[0], [str(binary), "init", "--no-daemon", "--binary", str(binary)])
        self.assertEqual(run.call_args.kwargs["cwd"], repo)
        self.assertEqual(run.call_args.kwargs["env"]["ROBOREV_DATA_DIR"], str(self.state / "roborev"))
        down = MagicMock(returncode=7, stdout="", stderr="kata: selected daemon is unavailable while connecting")
        with patch.object(local_env.os, "access", return_value=True), \
                patch.object(local_env.subprocess, "run", return_value=down) as run, \
                self.assertRaises(local_env.repo_init_module().ServiceUnavailable):
            services.kata_init(repo, "demo")
        self.assertEqual(run.call_args.args[0][1:], ["init", "--project", "demo"])
        self.assertEqual(run.call_args.kwargs["env"]["KATA_SERVER"], local_env.KATA_URL)

    def test_init_repo_reads_the_forge_kata_mapping_for_the_project(self):
        services = local_env.init_repo_services()
        listing = {"projects": [{"project_name": "demo", "status": "mapped",
                                 "repo": {"repo_path": "GSA/Demo"}},
                                {"project_name": "other", "status": "unmapped"}]}
        with patch.object(local_env, "forge_probe", return_value={"version": "1"}), \
                patch.object(local_env, "handoff_get", return_value=listing):
            self.assertEqual(services.kata_mapping("demo"), ("mapped", "gsa/demo"))
            self.assertEqual(services.kata_mapping("other"), ("unmapped", ""))
            self.assertEqual(services.kata_mapping("absent"), ("", ""))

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
                patch.object(local_env, "accept_command_output", side_effect=lambda command: {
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
        patch.object(local_env, "STATE", self.state).start()
        patch.object(local_env, "verify_pi", return_value="/usr/bin/pi").start()
        with patch.object(local_env, "seed_isolated_gitconfig") as seed, \
                patch.object(local_env.subprocess, "run") as run:
            run.return_value.stdout = ""
            local_env.accept_command_output("mcp")
        seed.assert_not_called()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/pi", "mcp", "list"])
        self.assertEqual(run.call_args.kwargs.get("cwd"), local_env.RUNTIME_ROOT)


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
        patch.object(local_env, "handoff_get", side_effect=get).start()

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

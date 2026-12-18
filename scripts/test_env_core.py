import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.parse
import urllib.request

import accept
import env_core
import local_env
import local_state
import services
import test_support


class RuntimeRootTests(unittest.TestCase):
    def test_normal_checkout_uses_source_root(self):
        source = Path("/checkout")
        with patch.object(subprocess, "run", return_value=MagicMock(
                returncode=0, stdout=".git\n")):
            self.assertEqual(local_env.resolve_runtime_root(source, {}), source)

    def test_linked_worktree_uses_git_common_checkout(self):
        source = Path("/checkout/.local/environment/forge/worktrees/repo/task")
        common = Path("/checkout/.git")
        with patch.object(subprocess, "run", return_value=MagicMock(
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
                patch.object(subprocess, "run") as run:
            root = Path(directory)
            self.assertEqual(local_env.resolve_runtime_root(
                Path("/worktree"), {"ENGINEER_RUNTIME_ROOT": str(root)}), root)
        run.assert_not_called()


class PiVersionTests(unittest.TestCase):
    def test_approved_runtime_is_accepted(self):
        config = {"pi_executable": "/test/pi"}
        with patch.object(subprocess, "run",
                          return_value=MagicMock(stdout=local_env.PI_VERSION + "\n")):
            self.assertEqual(local_env.verify_pi(config, env={}), "/test/pi")

    def test_other_versions_are_rejected(self):
        for version in ("1.0.3", f"{local_env.PI_VERSION}.1", ""):
            with self.subTest(version=version), \
                    patch.object(subprocess, "run",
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
        with patch.object(env_core, "STATE", state):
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
        with patch.object(env_core, "STATE", state):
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
        with patch.object(env_core, "STATE", state), \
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
            with patch.object(env_core, "STATE", Path(directory) / "environment"):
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
            with patch.object(env_core, "STATE", state):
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


class EnvCoreTests(test_support.LocalEnvironmentCase):
    """Tests for ports, process environments and the Forge extension copy."""

    def test_default_offset_keeps_existing_ports_and_saved_settings(self):
        self.assertNotIn("port_offset", json.loads((self.state / "environment.json").read_text()))
        self.assertIn("port = 18091\n", (self.state / "forge/config.toml").read_text())
        self.assertIn('listen = "127.0.0.1:17777"', (self.state / "kata/config.toml").read_text())
        self.assertEqual(local_env.PORTS, (17373, 17374, 17777, 18080, 18091))

    def test_port_offset_moves_every_generated_endpoint(self):
        self.addCleanup(local_env.configure_ports, local_env.PORT_OFFSET)
        local_env.configure_ports(1000)
        state = self.root / "offset-environment"
        patch.object(env_core, "STATE", state).start()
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
        with patch.object(socket, "socket") as probe:
            local_env.check_ports()
        bound = [call.args[0][1] for call in probe.return_value.__enter__.return_value.bind.call_args_list]
        self.assertEqual(bound, list(local_env.PORTS))
        local_env.configure_ports(0)
        with self.assertRaisesRegex(RuntimeError, "differs from the saved port_offset 1000"):
            local_env.settings()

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
        with patch.object(env_core, "HTTP", opener):
            self.assertEqual(local_env.get_json("http://127.0.0.1:1/x", timeout=5), {"ok": True})
        opener.open.assert_called_once_with("http://127.0.0.1:1/x", timeout=5)

    def test_require_html_checks_status_and_content_type(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status, response.headers = 200, {"Content-Type": "text/html; charset=utf-8"}
        with patch.object(env_core, "HTTP", opener):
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
        with patch.object(shutil, "which", return_value=str(explicit)):
            self.assertEqual(local_env.resolve_node("no node"), explicit.resolve())
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(local_env.resolve_node("no node", Path("~/node")), explicit.resolve())
        with patch.object(shutil, "which", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "no node here"):
            local_env.resolve_node("no node here")

    def test_managed_service_dispatches_by_name_to_the_current_function(self):
        for name in ("agentsview", "roborev", "kata", "forge"):
            with patch.object(services, f"managed_{name}", return_value={"name": name}) as managed:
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

        with patch.object(accept, "handoff_get", get):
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


if __name__ == "__main__":
    unittest.main()

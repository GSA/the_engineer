import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.parse
import urllib.request

import env_core
import local_env
import services
import test_support


class ServiceTests(test_support.LocalEnvironmentCase):
    """Tests for service clients, units, tracking, status and the supervisor."""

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
        with patch.object(services, "user_service_pid", return_value=111), \
                patch.object(services, "supervisor", return_value=None), \
                patch.object(socket, "socket") as fake_socket:
            fake_socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            warnings = local_env.roborev_warnings(proc_root=proc)
            self.assertEqual(len(warnings), 1)
            self.assertIn("PID 222", warnings[0])
            fake_socket.return_value.__enter__.return_value.connect_ex.return_value = 0
            warnings = local_env.roborev_warnings(proc_root=proc)
            self.assertEqual(sum("7373" in w for w in warnings), 2)
        with patch.object(services, "user_service_pid", side_effect=RuntimeError("inactive")), \
                patch.object(services, "supervisor", return_value={"children": {"roborev": 111}}), \
                patch.object(socket, "socket") as fake_socket:
            fake_socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            self.assertEqual(len(local_env.roborev_warnings(proc_root=proc)), 1)
        with patch.object(services, "user_service_pid", return_value=111), \
                patch.object(services, "supervisor", side_effect=RuntimeError("stale identity")), \
                patch.object(socket, "socket") as fake_socket:
            fake_socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            self.assertEqual(len(local_env.roborev_warnings(proc_root=proc)), 1)

    def test_pid_reuse_is_not_signaled(self):
        local_env.json_write(self.state / "runtime/supervisor.json",
                             {"pid": os.getpid(), "start_time": "not-the-current-process"})
        with patch.object(os, "kill") as kill, self.assertRaisesRegex(RuntimeError, "reused"):
            local_env.stop()
        kill.assert_not_called()

    def save_exited_supervisor(self):
        with subprocess.Popen(
                [sys.executable, "-c", "pass"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            process.wait(timeout=10)
        path = self.state / "runtime/supervisor.json"
        local_env.json_write(path, {"pid": process.pid, "start_time": "previous-instance"})
        return path

    def test_status_retains_stale_metadata_and_reports_independent_services(self):
        path = self.save_exited_supervisor()
        before = path.read_bytes()
        external = {"agentsview": {"unit": local_env.AGENTSVIEW_UNIT, "pid": 123}}
        errors = io.StringIO()
        with patch.object(services, "managed_services", return_value=external):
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
        with patch.object(os, "kill") as kill:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                local_env.stop()
        kill.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("No live supervisor", output.getvalue())
        self.assertIn("no process was signaled", output.getvalue())
        self.assertFalse((self.state / "runtime/shutdown.json").exists())

    def test_stop_without_supervisor_metadata_signals_nothing(self):
        with patch.object(os, "kill") as kill:
            with contextlib.redirect_stdout(io.StringIO()):
                local_env.stop()
        kill.assert_not_called()

    def test_supervisor_read_errors_remain_visible(self):
        local_env.json_write(self.state / "runtime/supervisor.json",
                             {"pid": os.getpid(), "start_time": "current"})
        with patch.object(services, "process_identity", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                local_env.supervisor()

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
        patch.object(services, "agentsview_request", return_value={
            "session_providers": [{"id": "copilot"}, {"id": "pi"}, {"id": "direct-api"}, {"id": "claude"}],
        }).start()
        return copilot, pi, path

    def test_private_pi_tracking_is_offline_and_only_uses_private_sessions(self):
        direct_api = self.direct_api_dirs()
        with patch.object(services, "agentsview_request", side_effect=AssertionError("network")), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_private_pi_tracking()
        config_path = self.state / "agentsview/config.toml"
        config = tomllib.loads(config_path.read_text())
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
        config = tomllib.loads(config_path.read_text())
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
        config = tomllib.loads(path.read_text())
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
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
        self.assertEqual(tomllib.loads(path.read_text())["agents"]["direct-api"]["dirs"], direct_api)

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
        with patch.object(services, "managed_agentsview", return_value={"pid": 123}) as managed:
            with patch.object(services, "api") as api:
                result = local_env.status()
        self.assertEqual(result["stack"], "stopped")
        self.assertEqual(result["agentsview_service"]["pid"], 123)
        api.assert_not_called()
        managed.assert_called_once()

    def test_running_status_refreshes_independent_service_pid(self):
        local_env.json_write(self.state / "runtime/supervisor.json", {})
        saved = {"pid": 456, "external_services": {"agentsview": {"pid": 123}}}
        current = {"unit": local_env.AGENTSVIEW_UNIT, "pid": 789}
        with patch.object(services, "managed_agentsview", return_value=current):
            with patch.object(services, "supervisor", return_value=saved):
                with patch.object(services, "api", return_value={"projects": []}):
                    result = local_env.status()
        self.assertEqual(result["stack"], "running")
        self.assertEqual(result["supervisor"]["external_services"]["agentsview"], current)
        self.assertEqual(result["agentsview_service"], current)

    def test_managed_agentsview_refuses_another_process(self):
        local_env.json_write(self.state / "agentsview-service.json", {"unit": local_env.AGENTSVIEW_UNIT})
        with patch.object(subprocess, "run", return_value=MagicMock(
                stdout="MainPID=123\nActiveState=active\n")):
            with patch.object(services, "agentsview_request", return_value={
                    "pid": 456, "healthy": True, "version": "test"}):
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    local_env.managed_agentsview()

    def test_agentsview_health_uses_the_actual_ping_endpoint(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = b'{"healthy":true}'
        with patch.object(env_core, "HTTP", opener):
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

        with patch.object(shutil, "which", return_value=str(node)):
            with patch.object(subprocess, "run", side_effect=systemctl) as run, \
                    patch.object(services, "check_ports"):
                with patch.object(services, "managed_roborev", return_value={"pid": 123}):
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
        with patch.object(shutil, "which", return_value=str(node)), \
                patch.object(subprocess, "run", return_value=MagicMock(returncode=0)), \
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
                with patch.object(shutil, "which", return_value=str(node)), \
                        patch.object(subprocess, "run", side_effect=systemctl) as run, \
                        patch.object(services, "check_ports"), \
                        patch.object(services, "user_service_pid", return_value=123), \
                        patch.object(os.path, "samefile", return_value=False), \
                        patch.object(env_core, "HTTP", opener), \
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
        with patch.object(services, "user_service_pid", return_value=123), \
                patch.object(os.path, "samefile", return_value=True) as samefile, \
                patch.object(env_core, "HTTP", opener):
            result = local_env.managed_roborev(required=True, binary=binary)
        self.assertEqual(result["pid"], 123)
        samefile.assert_called_once_with("/proc/123/exe", binary)

    def test_managed_roborev_waits_for_daemon_before_checking_executable(self):
        # Right after systemd starts the unit, MainPID is the Python wrapper, not roborev.
        opener = MagicMock()
        opener.open.side_effect = urllib.error.URLError("refused")
        with patch.object(services, "user_service_pid", return_value=123), \
                patch.object(os.path, "samefile",
                             side_effect=PermissionError("/proc/123/exe")) as samefile, \
                patch.object(env_core, "HTTP", opener):
            with self.assertRaises(urllib.error.URLError):
                local_env.managed_roborev(required=True, binary=self.root / "native-roborev")
        samefile.assert_not_called()

    def test_managed_roborev_refuses_another_process(self):
        local_env.json_write(self.state / "roborev-service.json", {"unit": local_env.ROBOREV_UNIT})
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = (
            b'{"pid":456,"ok":true,"version":"test"}')
        with patch.object(services, "user_service_pid", return_value=123):
            with patch.object(env_core, "HTTP", opener):
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    local_env.managed_roborev()

    def test_managed_roborev_checks_database_and_web_health(self):
        local_env.json_write(self.state / "roborev-service.json", {"unit": local_env.ROBOREV_UNIT})
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.side_effect = [b'{"pid":123,"ok":true,"version":"test"}', b'{"version":"test"}']
        response.status = 200
        response.headers = {"Content-Type": "text/html; charset=utf-8"}
        with patch.object(services, "user_service_pid", return_value=123):
            with patch.object(env_core, "HTTP", opener):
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
        with patch.object(services, "supervisor", return_value={"pid": 123, "external_services": external}):
            with patch.object(os, "kill") as kill:
                with patch.object(services, "check_ports") as ports:
                    with contextlib.redirect_stdout(io.StringIO()):
                        local_env.stop()
        kill.assert_called_once_with(123, signal.SIGTERM)
        ports.assert_called_once_with((17777, 18091))

    def test_status_includes_roborev_without_starting_forge(self):
        service = {"unit": local_env.ROBOREV_UNIT, "pid": 123}
        with patch.object(services, "managed_services", return_value={"roborev": service}):
            with patch.object(services, "api") as api:
                result = local_env.status()
        self.assertEqual(result["roborev_service"], service)
        self.assertIsNone(result["agentsview_service"])
        api.assert_not_called()

    def test_forge_run_is_explicit_and_uses_current_node_when_unspecified(self):
        node = self.node_executable()
        with patch.object(shutil, "which", return_value=str(node)):
            with patch.object(services, "check_ports") as ports:
                with patch.object(os, "execve", side_effect=RuntimeError("exec")) as execute:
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
        services.forge_probe.return_value = forge
        with patch.object(services, "api", return_value={"projects": []}) as api:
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
        with patch.object(shutil, "which", return_value=str(node)):
            with patch.object(subprocess, "run", return_value=MagicMock(returncode=0)) as run:
                with patch.object(services, "managed_forge", return_value={"pid": 123}):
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
        with patch.object(services, "user_service_pid", return_value=123):
            with patch.object(env_core, "HTTP", opener):
                service = local_env.managed_forge(required=True)
        self.assertEqual(service, {"unit": local_env.FORGE_UNIT, "pid": 123,
                                   "version": "test", "revision": "commit"})
        urls = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual([getattr(url, "full_url", url) for url in urls], [
            "http://127.0.0.1:18091/healthz", "http://127.0.0.1:18091/",
        ])

    def test_managed_forge_requires_marker_unless_installing(self):
        with patch.object(services, "user_service_pid") as pid:
            self.assertIsNone(local_env.managed_forge())
        pid.assert_not_called()

    def test_managed_forge_rejects_wrong_runtime_identity(self):
        for key, value in (("pid", 456), ("service", "other"), ("address", "0.0.0.0:18091"),
                           ("metadata", {"data_dir": "/other", "config_path": "/other/config"})):
            with self.subTest(key=key):
                self.forge_runtime(**{key: value})
                with patch.object(services, "user_service_pid", return_value=123):
                    with self.assertRaisesRegex(RuntimeError, "runtime identity"):
                        local_env.managed_forge(required=True)

    def test_managed_forge_rejects_invalid_health_and_dashboard(self):
        self.forge_runtime()
        with patch.object(services, "user_service_pid", return_value=123):
            for key, value in (("status", "error"), ("version", "other"), ("revision", "")):
                with self.subTest(key=key):
                    with patch.object(env_core, "HTTP", self.forge_opener(**{key: value})):
                        with self.assertRaisesRegex(RuntimeError, "database health"):
                            local_env.managed_forge(required=True)
            opener = self.forge_opener()
            opener.open.return_value.__enter__.return_value.headers = {"Content-Type": "application/json"}
            with patch.object(env_core, "HTTP", opener):
                with self.assertRaisesRegex(RuntimeError, "dashboard"):
                    local_env.managed_forge(required=True)

    def test_status_reports_managed_forge_without_unmanaged_probe(self):
        service = {"unit": local_env.FORGE_UNIT, "pid": 123, "version": "test", "revision": "commit"}
        with patch.object(services, "managed_services", return_value={"forge": service}):
            with patch.object(services, "api", return_value={"projects": []}):
                result = local_env.status()
        self.assertEqual(result["forge_service"], service)
        self.assertEqual(result["forge"], {"managed": True, **service})
        services.forge_probe.assert_not_called()

    def test_supervisor_launches_and_stops_only_unmanaged_forge(self):
        self.stub_service_binaries()
        external = {name: {"unit": name + ".service", "pid": 123}
                    for name in ("kata", "roborev", "agentsview")}
        process = MagicMock(pid=456)
        process.poll.return_value = None
        with patch.object(services, "managed_services", return_value=external), \
                patch.object(services, "check_ports") as ports, \
                patch.object(env_core, "HTTP", self.forge_opener()), \
                patch.object(subprocess, "Popen", return_value=process) as start, \
                patch.object(time, "sleep", side_effect=SystemExit(0)), \
                patch.object(signal, "signal"), \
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
        patcher = patch.object(env_core, "RUNTIME_ROOT", runtime)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_kata_service_installation_preserves_profile_and_is_repeatable(self):
        self.stub_service_binaries()
        config = self.state / "kata/config.toml"
        database = self.state / "kata/kata.db"
        database.write_bytes(b"persistent-task-fixture")
        before = config.read_bytes()
        with patch.object(subprocess, "run", return_value=MagicMock(returncode=0)) as run:
            with patch.object(services, "managed_kata", return_value={"pid": 123}):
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
                patch.object(services, "managed_services", return_value=external), \
                patch.object(services, "check_ports"), \
                patch.object(env_core, "HTTP", opener), \
                patch.object(subprocess, "Popen", return_value=process) as start, \
                patch.object(time, "sleep", side_effect=SystemExit(0)), \
                patch.object(signal, "signal"), \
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
        with patch.object(services, "kata_command", return_value=[sys.executable, str(probe)]), \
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
        with patch.object(services, "user_service_pid", return_value=123):
            with patch.object(env_core, "HTTP", opener):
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
        with patch.object(services, "user_service_pid") as pid:
            self.assertIsNone(local_env.managed_kata())
        pid.assert_not_called()

    def test_managed_kata_rejects_another_process(self):
        with patch.object(services, "user_service_pid", return_value=123):
            with patch.object(env_core, "HTTP", self.kata_opener(pid=456)):
                with self.assertRaisesRegex(RuntimeError, "managed user service"):
                    local_env.managed_kata(required=True)

    def test_managed_kata_rejects_wrong_database_and_invalid_health(self):
        good = {"ok": True, "version": "test", "schema_version": 30,
                "api_schema_version": "0.24.0", "db_path": str(self.state / "kata/kata.db")}
        for key, value in (("db_path", "/wrong/kata.db"), ("schema_version", 0),
                           ("schema_version", True), ("api_schema_version", ""),
                           ("version", "other"), ("ok", False)):
            with self.subTest(key=key, value=value):
                with patch.object(services, "user_service_pid", return_value=123):
                    with patch.object(env_core, "HTTP", self.kata_opener(health={**good, key: value})):
                        with self.assertRaisesRegex(RuntimeError, "private profile"):
                            local_env.managed_kata(required=True)

    def test_all_four_independent_services_leave_no_supervised_ports(self):
        self.assertEqual(local_env.supervised_ports(dict.fromkeys(local_env.SERVICE_PORTS)), ())

    def test_stopped_supervisor_status_still_reports_kata(self):
        service = {"unit": local_env.KATA_UNIT, "pid": 123}
        with patch.object(services, "managed_services", return_value={"kata": service}):
            with patch.object(services, "api") as api:
                result = local_env.status()
        self.assertEqual(result["stack"], "stopped")
        self.assertEqual(result["kata_service"], service)
        api.assert_not_called()

    def test_supervisor_without_owned_children_cleans_up_and_keeps_services(self):
        self.stub_service_binaries()
        external = {name: {"unit": name + ".service", "pid": 123}
                    for name in local_env.SERVICE_PORTS}
        with patch.object(services, "managed_services", return_value=external):
            with patch.object(services, "check_ports") as ports:
                with patch.object(services, "register_project"):
                    with patch.object(subprocess, "Popen") as start:
                        with patch.object(time, "sleep", side_effect=SystemExit(0)):
                            with patch.object(signal, "signal"):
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
        with patch.object(services, "supervisor", return_value={"pid": 123, "external_services": external}):
            with patch.object(os, "kill") as kill:
                with patch.object(services, "check_ports") as ports:
                    with contextlib.redirect_stdout(io.StringIO()):
                        local_env.stop()
        kill.assert_called_once_with(123, signal.SIGTERM)
        ports.assert_called_once_with(())

    def test_service_readiness_waits_for_runtime_record(self):
        readiness = MagicMock(side_effect=[FileNotFoundError("not published yet"), {"pid": 123}])
        with patch.object(subprocess, "run", return_value=MagicMock(returncode=3)):
            with patch.object(services, "check_ports"), patch.object(time, "sleep"):
                local_env.install_user_service(local_env.AGENTSVIEW_UNIT, "agentsview-run", "test",
                                               (18080,), readiness)
        self.assertEqual(readiness.call_count, 2)


if __name__ == "__main__":
    unittest.main()

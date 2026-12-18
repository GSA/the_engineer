import contextlib
import io
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import env_core
import librarian_binding
import local_env
import test_support


class LibrarianBindingTests(test_support.LocalEnvironmentCase):
    """Tests for the optional Librarian MCP binding."""

    def test_setup_without_corpus_omits_librarian_and_records_no_corpus(self):
        state = self.root / "fresh-environment"
        with patch.object(env_core, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(None, self.binary)
            environment = json.loads((state / "environment.json").read_text())
            servers = json.loads((state / "pi/mcp.json").read_text())["mcpServers"]
            # Rerunning without a corpus is idempotent.
            local_env.setup(None, self.binary)
        self.assertNotIn("corpus", environment)
        self.assertEqual(set(servers), {"kata", "kenn-forge"})

    def test_setup_removing_dev_tools_keeps_librarian_and_drops_their_pi_settings(self):
        patch.object(env_core, "RUNTIME_ROOT", local_env.ROOT).start()
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary)
            self.assertTrue((self.state / "pi/extensions/forge-workspace").is_dir())
            local_env.setup(self.corpus, None, without_dev_tools=True)
        self.assertNotIn("forge_binary", json.loads((self.state / "environment.json").read_text()))
        self.assertEqual(set(json.loads((self.state / "pi/mcp.json").read_text())["mcpServers"]),
                         {"the-librarian"})
        self.assertFalse((self.state / "pi/extensions/forge-workspace").exists())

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
        with patch.object(env_core, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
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

    def test_explicit_librarian_binding_without_reader_omits_the_flag(self):
        # The current toolkit rejects --reader and loads its reader module from
        # --root, so a reader-free binding must not persist that flag.
        executable, _, selection = self.explicit_librarian()
        state = self.root / "current-toolkit-environment"
        toolkit = executable.parents[2]
        with patch.object(env_core, "STATE", state), contextlib.redirect_stdout(io.StringIO()):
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
        with patch.object(librarian_binding, "check_librarian_binding", side_effect=RuntimeError("shared check")) as check, \
                self.assertRaisesRegex(RuntimeError, "shared check"):
            local_env.configure_librarian(toolkit, executable, reader, selection)
        check.assert_called_once()

    def test_explicit_librarian_selection_outside_root_is_rejected_without_writes(self):
        executable, reader, _ = self.explicit_librarian()
        state = self.root / "outside-selection-environment"
        outside = self.root / "outside-selection.json"
        outside.touch()
        with patch.object(env_core, "STATE", state), \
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
        with patch.object(env_core, "STATE", state), \
                patch.object(os, "access", side_effect=access), \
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
        with patch.object(env_core, "STATE", custom_state), contextlib.redirect_stdout(io.StringIO()):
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
        with patch.object(env_core, "STATE", cli_state), \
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
        with patch.object(librarian_binding, "unmanaged_binding_candidates", return_value=kwargs.pop("unmanaged", [])), \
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
        with patch.object(env_core, "STATE", self.root / "explicit-environment"), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.setup(self.corpus, self.binary, executable, None, toolkit, selection)
            self.configure_quietly(toolkit, audit=True)
            local_env.setup(self.corpus, self.binary, executable, None, toolkit, selection)
            saved = json.loads((local_env.STATE / "pi/mcp.json").read_text())
            self.assertEqual(saved["mcpServers"]["the-librarian"]["args"][-3:],
                             ["--audit-log", "--agent-label", "pi-forge"])


if __name__ == "__main__":
    unittest.main()

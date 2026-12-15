import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

import desktop
import engineer
import host_setup
import local_env
import local_state


def answers(*replies):
    """An ask() that returns scripted replies and records each question."""
    asked = []
    replies = list(replies)

    def ask(question, default):
        asked.append(question)
        return replies.pop(0) if replies else default
    ask.asked = asked
    return ask


class EngineerTestCase(unittest.TestCase):
    def setUp(self):
        # engineer.main() runs under umask 077; parents created by private_dir must match.
        self.addCleanup(os.umask, os.umask(0o077))
        self.temporary = tempfile.TemporaryDirectory(prefix="engineer-test-", dir=local_state.state_parent())
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "checkout/.local/environment"
        self.addCleanup(patch.stopall)
        patch.object(local_env, "STATE", self.state).start()
        patch.object(engineer, "HOME", self.home).start()
        patch.object(engineer, "LOCAL", self.root / "checkout/.local").start()
        patch.object(engineer.copilot_env, "TOOLS_BIN", self.home / ".local/engineer/npm/bin").start()
        self.commands = []
        patch.object(engineer, "run", side_effect=self.fake_run).start()

    def fake_run(self, command, **kwargs):
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 0, "active\n", "")

    def installed_state(self):
        local_env.private_dir(self.state)
        local_env.private_dir(self.state / "pi")
        local_env.json_write(self.state / "environment.json", {"forge_binary": "/x", "unit_prefix": "engineer"})
        local_env.json_write(self.state / "pi/models.json", {"providers": {"usai": {
            "baseUrl": "https://usai.example.test/v1", "api": "openai-completions",
            "apiKey": "${USAI_API_KEY}", "models": [{"id": "claude-sonnet-5.5"}]}}})
        local_env.json_write(self.state / "usai.json", {
            "model": "claude-sonnet-5.5", "review_model": "gpt-6.1-sol-latest-guardrails-defaultv2"})


class CommandLineTests(EngineerTestCase):
    def test_every_documented_verb_is_routed_and_none_takes_a_secret(self):
        parser = engineer.build_parser()
        for verb in ("install", "doctor", "start", "stop", "status", "key", "models", "login",
                     "add-repo", "pi", "copilot", "preflight", "update", "uninstall"):
            with self.subTest(verb=verb):
                self.assertIn(verb, parser.format_help())
        for verb, option in (("install", "--key"), ("key", "--key"), ("install", "--api-key")):
            with self.subTest(option=option), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parser.parse_args([verb, option, "secret"])

    def test_preflight_passes_its_options_to_the_gate_script_and_reports_its_exit(self):
        for code, expected in ((0, 0), (1, 1)):
            with self.subTest(code=code), patch.object(
                    engineer, "run", return_value=Mock(returncode=code)) as run:
                self.assertEqual(engineer.main(["preflight", "--json", "--base", "main"]), expected)
            argv = run.call_args.args[0]
            self.assertEqual(argv[1:], [str(engineer.ROOT / "scripts/workflow-gates.py"), "preflight",
                                        "--base", "main", "--json"])

    def test_errors_are_one_plain_line_without_a_traceback(self):
        with patch.object(engineer, "doctor", side_effect=RuntimeError("something is off")), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(engineer.main(["doctor"]), 1)
        self.assertEqual(errors.getvalue(), "Problem: something is off\n")


class EnvironmentTests(EngineerTestCase):
    def test_main_puts_engineers_own_node_and_tools_first_on_path(self):
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}), \
                patch.object(engineer, "doctor", return_value=True):
            engineer.main(["doctor"])
            path = os.environ["PATH"].split(os.pathsep)
        self.assertEqual(path[:2], [str(self.home / ".local/engineer/npm/bin"),
                                    str(self.home / ".local/engineer/node/bin")])

    def test_update_reruns_install_from_the_updated_code(self):
        with patch.object(engineer.os, "execv") as execv:
            engineer.update(engineer.build_parser().parse_args(["update", "--yes"]))
        self.assertEqual(self.commands[0][-2:], ["pull", "--ff-only"])
        argv = execv.call_args.args[1]
        self.assertEqual(argv[1:], [str(engineer.ROOT / "scripts/engineer.py"), "install", "--yes"])


class KeyTests(EngineerTestCase):
    def setUp(self):
        super().setUp()
        self.installed_state()
        patch.object(engineer.sys.stdin, "isatty", return_value=True).start()

    def save(self, fetch, ask=None, key="test-only-token"):
        with patch.object(engineer.getpass, "getpass", return_value=key), \
                patch.object(engineer.local_env, "fetch_usai_catalog", side_effect=lambda base, key: {"models": fetch(base, key), "model_limits": {}}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            engineer.save_key(ask or answers())
        return output.getvalue()

    def test_checked_key_is_saved_privately_and_never_printed(self):
        output = self.save(lambda base, key: ["claude-sonnet-5.5", "gpt-6.1-sol-latest-guardrails-defaultv2"])
        path = self.state / "secrets/usai-api-key"
        self.assertEqual(path.read_text(), "test-only-token\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("test-only-token", output)
        self.assertIn("USAi accepted the key", output)

    def test_rejected_key_is_not_saved_and_says_so_plainly(self):
        def fetch(base, key):
            raise RuntimeError("USAi model list returned HTTP 401; redirects are refused; response body not logged")
        with self.assertRaisesRegex(RuntimeError, "USAi rejected this key"):
            self.save(fetch)
        self.assertFalse((self.state / "secrets/usai-api-key").exists())

    def test_unreachable_usai_saves_only_after_consent(self):
        def fetch(base, key):
            raise urllib.error.URLError("no route")
        with self.assertRaisesRegex(RuntimeError, "Nothing was saved"):
            self.save(fetch, answers(False))
        self.assertFalse((self.state / "secrets/usai-api-key").exists())
        self.save(fetch, answers(True))
        self.assertTrue((self.state / "secrets/usai-api-key").exists())

    def test_key_accepts_piped_stdin_and_refuses_offline_save_without_tty(self):
        output = io.StringIO()
        with patch.object(engineer.sys, "stdin", io.StringIO("piped-test-only-token\n")), \
                patch.object(engineer.local_env.getpass, "getpass", side_effect=AssertionError("tty prompt")), \
                patch.object(engineer.local_env, "fetch_usai_catalog",
                             return_value={"models": ["claude-sonnet-5.5", "gpt-6.1-sol-latest-guardrails-defaultv2"],
                                           "model_limits": {}}), \
                contextlib.redirect_stdout(output):
            engineer.save_key(answers(True))
        path = self.state / "secrets/usai-api-key"
        self.assertEqual(path.read_text(), "piped-test-only-token\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("piped-test-only-token", output.getvalue())
        self.assertNotIn("Paste your USAi API key", output.getvalue())
        path.unlink()
        with patch.object(engineer.sys, "stdin", io.StringIO("piped-test-only-token\n")), \
                patch.object(engineer.local_env, "fetch_usai_catalog",
                             side_effect=urllib.error.URLError("no route")), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "Nothing was saved"):
                engineer.save_key(answers(True))
        self.assertFalse(path.exists())


class ModelMenuTests(unittest.TestCase):
    def test_enter_keeps_current_and_numbers_or_names_select(self):
        options = ["a", "b", "c"]
        for replies, expected in (([""], "b"), (["3"], "c"), (["a"], "a"), (["9", "x", "1"], "a")):
            with self.subTest(replies=replies), contextlib.redirect_stdout(io.StringIO()):
                pending = iter(replies)
                self.assertEqual(engineer.choose("Pick", options, "b", reply=lambda prompt: next(pending)), expected)

    def test_reviewer_choices_exclude_the_coder_family_and_embeddings(self):
        catalog = ["claude-sonnet-5.5", "claude-opus-5.5", "gpt-6.1-sol-latest-guardrails-defaultv2",
                   "gemini-4-argon", "cohere-v4", "llama_4_maverick"]
        self.assertEqual(engineer.chat_models(catalog),
                         ["claude-opus-5.5", "claude-sonnet-5.5", "gemini-4-argon",
                          "gpt-6.1-sol-latest-guardrails-defaultv2"])
        self.assertEqual(engineer.reviewer_models(catalog, "claude-sonnet-5.5"),
                         ["gemini-4-argon", "gpt-6.1-sol-latest-guardrails-defaultv2"])
        self.assertEqual(engineer.copilot_models(catalog), ["claude-opus-5.5", "claude-sonnet-5.5"])


class InstallQuestionTests(EngineerTestCase):
    def test_copilot_defaults_to_usai_for_people_without_copilot(self):
        ask = answers()
        choices = engineer.install_choices(ask, saved={}, copilot_flag=None)
        self.assertEqual(choices, {"copilot": True, "copilot_command": True, "dev_tools": True,
                                   "pi_command": True})

    def test_developer_tools_question_and_flag(self):
        ask = answers()
        self.assertTrue(engineer.install_choices(ask, saved={}, copilot_flag=None)["dev_tools"])
        self.assertTrue(any("developer tools" in question for question in ask.asked))
        ask = answers()
        self.assertFalse(engineer.install_choices(ask, saved={}, copilot_flag="no",
                                                  dev_tools_flag="no")["dev_tools"])
        self.assertFalse(any("developer tools" in question for question in ask.asked))
        saved = {"copilot": True, "copilot_command": True, "dev_tools": True, "pi_command": True}
        self.assertTrue(engineer.install_choices(answers(), saved=saved, copilot_flag=None)["dev_tools"])
        self.assertFalse(engineer.install_choices(answers(), saved=saved, copilot_flag=None,
                                                  dev_tools_flag="no")["dev_tools"])

    def test_dev_tools_flag_parses_on_install_and_update_and_simple_is_gone(self):
        parser = engineer.build_parser()
        self.assertEqual(parser.parse_args(["install", "--dev-tools", "no"]).dev_tools, "no")
        self.assertEqual(parser.parse_args(["update", "--dev-tools", "yes"]).dev_tools, "yes")
        for command in ("install", "update"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args([command, "--simple"])

    def test_existing_copilot_users_keep_plain_copilot_unless_they_choose_usai(self):
        (self.home / ".copilot").mkdir()
        ask = answers(True)
        choices = engineer.install_choices(ask, saved={}, copilot_flag=None)
        self.assertTrue(choices["copilot"])
        self.assertFalse(choices["copilot_command"])
        self.assertTrue(any("GitHub Copilot" in question for question in ask.asked))

    def test_saved_answers_are_reused_without_asking_again(self):
        saved = {"copilot": False, "copilot_command": False, "dev_tools": False, "pi_command": False}
        ask = answers()
        self.assertEqual(engineer.install_choices(ask, saved=saved, copilot_flag=None), saved)
        self.assertEqual(ask.asked, [])
        self.assertTrue(engineer.install_choices(ask, saved=saved, copilot_flag="yes")["copilot"])

    def test_install_refuses_a_checkout_set_up_by_the_older_scripts(self):
        self.installed_state()
        with self.assertRaisesRegex(RuntimeError, "older scripts"):
            engineer.check_install_owner()


class InstallRecordTests(EngineerTestCase):
    def test_units_are_recorded_before_the_build_so_a_failed_install_can_be_undone(self):
        seen = []

        def fake_run(command, **kwargs):
            self.commands.append(command)
            if "dist/install.py" in " ".join(map(str, command)):
                seen.append(list((engineer.load_manifest() or {}).get("units", [])))
                return subprocess.CompletedProcess(command, 1, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")
        engineer.run.side_effect = fake_run
        with patch.object(engineer.host_setup, "prepare", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "build"):
            engineer.install(engineer.build_parser().parse_args(["install", "--yes", "--copilot", "no"]))
        self.assertEqual(seen, [[f"engineer-{name}.service" for name in engineer.SERVICES]])

    def install_without_dev_tools(self, record=None):
        if record is not None:
            engineer.save_manifest(record)
        installs = []

        def fake_run(command, **kwargs):
            self.commands.append(command)
            if "dist/install.py" in " ".join(map(str, command)):
                installs.append(command)
                return subprocess.CompletedProcess(command, 1, "", "")
            if "--property=FragmentPath" in command:
                return subprocess.CompletedProcess(command, 0, str(self.state / "systemd" / command[3]), "")
            return subprocess.CompletedProcess(command, 0, "", "")
        engineer.run.side_effect = fake_run
        with patch.object(engineer.host_setup, "prepare", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "build"):
            engineer.install(engineer.build_parser().parse_args(
                ["install", "--yes", "--copilot", "no", "--dev-tools", "no"]))
        return installs

    def test_install_without_dev_tools_records_and_builds_only_agentsview(self):
        installs = self.install_without_dev_tools()
        self.assertIn("--without-dev-tools", installs[0])
        record = engineer.load_manifest()
        self.assertEqual(record["units"], ["engineer-agentsview.service"])
        self.assertFalse(record["choices"]["dev_tools"])
        self.assertEqual(engineer.units(), ["engineer-agentsview.service"])

    def test_dropping_dev_tools_disables_only_their_units(self):
        all_units = [f"engineer-{name}.service" for name in engineer.SERVICES]
        self.install_without_dev_tools({"units": all_units, "repos": [], "choices": {
            "copilot": False, "copilot_command": False, "dev_tools": True, "pi_command": True}})
        disabled = [command[-1] for command in self.commands if command[:3] == ["systemctl", "--user", "disable"]]
        self.assertEqual(sorted(disabled), sorted(set(all_units) - {"engineer-agentsview.service"}))

    def test_default_install_keeps_all_four_services_and_no_dev_tools_flag(self):
        installs = []

        def fake_run(command, **kwargs):
            if "dist/install.py" in " ".join(map(str, command)):
                installs.append(command)
                return subprocess.CompletedProcess(command, 1, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")
        engineer.run.side_effect = fake_run
        with patch.object(engineer.host_setup, "prepare", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "build"):
            engineer.install(engineer.build_parser().parse_args(["install", "--yes", "--copilot", "no"]))
        self.assertNotIn("--without-dev-tools", installs[0])
        self.assertTrue(engineer.load_manifest()["choices"]["dev_tools"])

    def test_prefix_is_owned_only_when_this_install_created_it(self):
        record = {}
        (self.home / ".local/engineer").mkdir(parents=True)
        with patch.object(engineer.host_setup, "install_apt_packages", return_value=[]), \
                patch.object(engineer.host_setup, "ensure_systemd"), \
                patch.object(engineer.host_setup, "install_node", return_value=False), \
                patch.object(engineer.host_setup, "install_npm_package", return_value=False), \
                patch.object(engineer.host_setup, "ensure_fd", return_value=False):
            host_setup.prepare(lambda *a: True, want_copilot=False, record=record,
                               pi_version="1.5.2", home=self.home)
            self.assertFalse(record.get("prefix"))
            other = self.root / "fresh-home"
            other.mkdir()
            host_setup.prepare(lambda *a: True, want_copilot=False, record=record,
                               pi_version="1.5.2", home=other)
        self.assertTrue(record["prefix"])


class PocketEngineerTests(EngineerTestCase):
    """Pocket Engineer (GSA/pocket-engineer) may already be installed in the same home."""

    def make_pocket(self, name="pocket-engineer", key="pocket-test-token\n", mode=0o600, app=True):
        if app:
            (self.home / ".local/share" / name).mkdir(parents=True)
        config = self.home / ".config" / name
        config.mkdir(parents=True, mode=0o700)
        if key is not None:
            path = config / "usai-api-key"
            path.write_text(key)
            path.chmod(mode)
        return config

    def test_a_home_without_pocket_engineer_is_not_detected(self):
        self.assertIsNone(engineer.detect_pocket_engineer())

    def test_pocket_engineer_is_detected_by_its_folder_and_its_private_key_is_found(self):
        config = self.make_pocket()
        found = engineer.detect_pocket_engineer()
        self.assertEqual(found.key, config / "usai-api-key")

    def test_the_older_simple_engineer_name_is_detected_too(self):
        config = self.make_pocket("simple-engineer")
        self.assertEqual(engineer.detect_pocket_engineer().key, config / "usai-api-key")

    def test_a_usable_key_under_the_older_name_wins_over_a_keyless_newer_install(self):
        self.make_pocket(key=None)
        config = self.make_pocket("simple-engineer")
        found = engineer.detect_pocket_engineer()
        self.assertEqual(found.key, config / "usai-api-key")

    def test_pocket_engineer_without_a_key_is_detected_with_no_key(self):
        self.make_pocket(key=None)
        found = engineer.detect_pocket_engineer()
        self.assertIsNotNone(found)
        self.assertIsNone(found.key)

    def test_a_key_that_others_can_read_is_not_offered_for_reuse(self):
        self.make_pocket(mode=0o644)
        self.assertIsNone(engineer.detect_pocket_engineer().key)

    def test_a_symlinked_key_is_not_offered_for_reuse(self):
        config = self.make_pocket(key=None)
        target = self.root / "elsewhere"
        target.write_text("pocket-test-token\n")
        target.chmod(0o600)
        (config / "usai-api-key").symlink_to(target)
        self.assertIsNone(engineer.detect_pocket_engineer().key)

    def reuse(self, ask, fetch=None):
        self.installed_state()
        calls = []

        def fake_fetch(base, key):
            calls.append(key)
            if fetch:
                return fetch(base, key)
            return {"models": ["claude-sonnet-5.5"], "model_limits": {}}
        with patch.object(engineer.local_env, "fetch_usai_catalog", side_effect=fake_fetch), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            saved = engineer.reuse_pocket_key(ask)
        return saved, calls, output.getvalue()

    def test_accepting_reuse_checks_then_saves_the_key_privately_without_printing_it(self):
        self.make_pocket()
        saved, calls, output = self.reuse(answers(True))
        path = self.state / "secrets/usai-api-key"
        self.assertTrue(saved)
        self.assertEqual(calls, ["pocket-test-token"])
        self.assertEqual(path.read_text(), "pocket-test-token\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("pocket-test-token", output)
        self.assertEqual((self.home / ".config/pocket-engineer/usai-api-key").read_text(), "pocket-test-token\n")

    def test_declining_reuse_saves_nothing_and_never_contacts_usai(self):
        self.make_pocket()
        saved, calls, _ = self.reuse(answers(False))
        self.assertFalse(saved)
        self.assertEqual(calls, [])
        self.assertFalse((self.state / "secrets/usai-api-key").exists())

    def test_a_rejected_pocket_key_is_not_saved_and_install_can_fall_back_to_a_new_key(self):
        self.make_pocket()

        def reject(base, key):
            raise RuntimeError("USAi model list returned HTTP 401; response body not logged")
        saved, _, output = self.reuse(answers(True), reject)
        self.assertFalse(saved)
        self.assertFalse((self.state / "secrets/usai-api-key").exists())
        self.assertIn("did not work", output)
        self.assertNotIn("pocket-test-token", output)

    def test_no_question_is_asked_without_a_usable_pocket_key(self):
        ask = answers(True)
        saved, calls, _ = self.reuse(ask)
        self.assertFalse(saved)
        self.assertEqual(ask.asked, [])
        self.assertEqual(calls, [])

    def test_pocket_engineer_on_an_older_python_gets_upgrade_steps(self):
        self.make_pocket()
        with self.assertRaisesRegex(RuntimeError, r"Ubuntu 26\.04.*try-in-a-second-wsl-distro"):
            engineer.check_pocket_host(version=(3, 12, 3))
        engineer.check_pocket_host(version=(3, 14, 0))

    def test_an_older_python_without_pocket_engineer_gets_a_plain_requirement(self):
        with self.assertRaisesRegex(RuntimeError, r"needs Python 3\.14\+.*3\.13") as raised:
            engineer.check_pocket_host(version=(3, 13, 1))
        self.assertNotIn("Pocket", str(raised.exception))
        engineer.check_pocket_host(version=(3, 14, 0))

    def test_install_offers_the_pocket_key_after_the_build_and_skips_the_blank_prompt(self):
        self.make_pocket()
        asked = answers()
        with patch.object(engineer.host_setup, "prepare", return_value={}), \
                patch.object(engineer, "make_ask", return_value=asked), \
                patch.object(engineer.sys.stdin, "isatty", return_value=True), \
                patch.object(engineer, "reuse_pocket_key", return_value=True) as reuse, \
                patch.object(engineer, "save_key", side_effect=AssertionError("prompted")), \
                patch.object(engineer, "github_signed_in", return_value=True), \
                patch.object(engineer, "doctor", return_value=True), \
                patch.object(engineer, "check_pocket_host"), \
                patch.object(engineer.host_setup, "write_shell_block"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            engineer.install(engineer.build_parser().parse_args(["install", "--copilot", "no"]))
        reuse.assert_called_once()
        self.assertIn("Pocket Engineer", output.getvalue())


class UninstallFixture(EngineerTestCase):
    def setUp(self):
        super().setUp()
        self.fragments = {"engineer-kata.service": str(self.state / "systemd/engineer-kata.service")}

        def fake_run(command, **kwargs):
            self.commands.append(command)
            if "--property=FragmentPath" in command:
                return subprocess.CompletedProcess(command, 0, self.fragments.get(command[3], "") + "\n", "")
            if "--property=LoadState" in command:
                return subprocess.CompletedProcess(command, 0, "loaded\n" if command[3] in self.fragments else "not-found\n", "")
            return subprocess.CompletedProcess(command, 0, "", "")
        engineer.run.side_effect = fake_run

    def manifest(self, **extra):
        record = {"schema": engineer.MANIFEST_SCHEMA, "units": ["engineer-kata.service"],
                  "prefix": True, "kata_config_existed": False, "repos": [], **extra}
        engineer.save_manifest(record)
        return record


class UninstallTests(UninstallFixture):
    def test_units_owned_by_another_checkout_are_not_disabled(self):
        self.manifest(units=["engineer-kata.service", "engineer-forge.service"])
        self.fragments["engineer-forge.service"] = "/other/checkout/.local/environment/systemd/engineer-forge.service"
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(True), purge=False)
        self.assertIn(["systemctl", "--user", "disable", "--now", "engineer-kata.service"], self.commands)
        self.assertNotIn(["systemctl", "--user", "disable", "--now", "engineer-forge.service"], self.commands)

    def test_only_repository_hooks_added_by_add_repo_are_removed(self):
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self.manifest(repos=[{"path": str(repo), "guard_added": False, "hooks_added": True}])
        with patch.object(local_env.repo_init_module(), "remove_guard") as remove_guard, \
                contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(True), purge=False)
        remove_guard.assert_not_called()
        self.assertTrue(any(command[-2:] == ["hook", "uninstall"] for command in self.commands))

    def test_uninstall_without_an_install_record_changes_nothing(self):
        with self.assertRaisesRegex(RuntimeError, "install record"):
            engineer.uninstall(answers(True), purge=False)
        self.assertEqual(self.commands, [])

    def test_uninstall_reverses_only_recorded_items_and_keeps_data(self):
        self.manifest()
        (self.home / ".local/engineer/npm/bin").mkdir(parents=True)
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "kata").symlink_to(local_env.RUNTIME_ROOT / "kata/kata")
        (bin_dir / "roborev").symlink_to("/somewhere/else/roborev")
        (self.home / ".kata").mkdir()
        (self.home / ".kata/config.toml").write_text('active_daemon = "local"\n')
        host_setup.write_shell_block(host_setup.shell_block("/opt/eng"), self.home)
        local_env.private_dir(self.state)
        (self.state / "keep.db").write_text("tasks")
        units = self.home / ".config/systemd/user"
        units.mkdir(parents=True)
        (units / "engineer-kata.service").symlink_to(self.state / "systemd/engineer-kata.service")
        (units / "other.service").write_text("[Unit]\n")
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(True), purge=False)
        self.assertIn(["systemctl", "--user", "disable", "--now", "engineer-kata.service"], self.commands)
        self.assertFalse((bin_dir / "kata").is_symlink())
        self.assertTrue((bin_dir / "roborev").is_symlink())
        self.assertFalse((self.home / ".kata/config.toml").exists())
        self.assertFalse((self.home / ".local/engineer").exists())
        self.assertNotIn(host_setup.SHELL_START, (self.home / ".bashrc").read_text())
        self.assertTrue((self.state / "keep.db").exists())
        self.assertFalse((units / "engineer-kata.service").is_symlink())
        self.assertTrue((units / "other.service").exists())
        self.assertIsNone(engineer.load_active_manifest())
        self.assertTrue(engineer.load_manifest()["uninstalled"])

    def test_reinstall_after_a_data_keeping_uninstall_is_allowed(self):
        self.manifest()
        self.installed_state()
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(True), purge=False)
        engineer.check_install_owner()
        with self.assertRaisesRegex(RuntimeError, "already removed"):
            engineer.uninstall(answers(True), purge=False)

    def test_retry_never_stops_services_owned_by_another_checkout(self):
        self.manifest(units=["engineer-kata.service", "engineer-forge.service"])
        self.fragments["engineer-forge.service"] = "/other/checkout/.local/environment/systemd/engineer-forge.service"
        engineer.stop_services(quiet=True)
        engineer.restart_agents()
        stopped = [command for command in self.commands if command[2:3] in (["stop"], ["try-restart"])]
        self.assertIn(["systemctl", "--user", "stop", "engineer-kata.service"], stopped)
        self.assertFalse(any("engineer-forge.service" in command for command in stopped))

    def test_existing_kata_config_is_left_in_place(self):
        self.manifest(kata_config_existed=True)
        (self.home / ".kata").mkdir()
        (self.home / ".kata/config.toml").write_text("mine\n")
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(True), purge=False)
        self.assertEqual((self.home / ".kata/config.toml").read_text(), "mine\n")

    def test_declining_changes_nothing(self):
        self.manifest()
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(False), purge=False)
        self.assertEqual(self.commands, [])
        self.assertIsNotNone(engineer.load_manifest())

    def test_purge_needs_the_typed_phrase(self):
        self.manifest()
        local_env.private_dir(self.state)
        with patch("builtins.input", return_value="yes"), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "not deleted"):
                engineer.uninstall(answers(True), purge=True)
        self.assertTrue(self.state.exists())
        self.manifest()
        with patch("builtins.input", return_value="delete my data"), contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(True), purge=True)
        self.assertFalse(engineer.LOCAL.exists())


class AddRepoTests(EngineerTestCase):
    def test_add_repo_records_which_protections_it_added(self):
        self.installed_state()
        engineer.save_manifest({"units": [], "repos": []})
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        hooks = repo / ".git/hooks"
        (hooks / "post-commit").write_text("#!/bin/sh\nroborev post-commit\n")

        def init(path):
            local_env.repo_init_module().install_guard(repo)
            return 0
        with patch.object(engineer.local_env, "init_repo", side_effect=init), \
                contextlib.redirect_stdout(io.StringIO()):
            engineer.add_repo(engineer.build_parser().parse_args(["add-repo", str(repo)]))
        self.assertEqual(engineer.load_manifest()["repos"],
                         [{"path": str(repo.resolve()), "guard_added": True, "hooks_added": False}])
        self.assertEqual(engineer.repo_paths(), [str(repo.resolve())])

    def test_add_repo_records_protections_it_added_even_when_a_later_step_fails(self):
        self.installed_state()
        engineer.save_manifest({"units": [], "repos": []})
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)

        def partial(path):
            hook = repo / ".git/hooks/post-commit"
            hook.write_text("#!/bin/sh\nroborev post-commit\n")
            return 1
        with patch.object(engineer.local_env, "init_repo", side_effect=partial), \
                contextlib.redirect_stdout(io.StringIO()):
            engineer.add_repo(engineer.build_parser().parse_args(["add-repo", str(repo)]))
        with patch.object(engineer.local_env, "init_repo", return_value=0), \
                contextlib.redirect_stdout(io.StringIO()):
            engineer.add_repo(engineer.build_parser().parse_args(["add-repo", str(repo)]))
        self.assertTrue(engineer.load_manifest()["repos"][0]["hooks_added"])


class DoctorTests(EngineerTestCase):
    def test_failures_are_translated_into_engineer_commands(self):
        self.installed_state()
        engineer.save_manifest({"units": [], "repos": []})
        with patch.object(engineer.local_env, "accept", return_value=["usai-key", "service:forge", "github-login"]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(engineer.doctor())
        text = output.getvalue()
        self.assertIn("./engineer key", text)
        self.assertIn("./engineer start", text)
        self.assertIn("./engineer login", text)

    def test_without_dev_tools_doctor_dashboards_and_add_repo_explain_the_choice(self):
        self.installed_state()
        engineer.save_manifest({"units": ["engineer-agentsview.service"], "repos": [],
                                "choices": {"dev_tools": False}})
        with patch.object(engineer.local_env, "accept", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertTrue(engineer.doctor())
        self.assertIn("--dev-tools yes", output.getvalue())
        self.assertNotIn("Forge", engineer.dashboards())
        self.assertIn("AgentsView", engineer.dashboards())
        with self.assertRaisesRegex(RuntimeError, "--dev-tools yes"):
            engineer.add_repo(engineer.build_parser().parse_args(["add-repo", str(self.root)]))

    def test_doctor_on_a_fresh_checkout_points_at_install(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(engineer.doctor())
        self.assertIn("./engineer install", output.getvalue())


class DesktopFixture(UninstallFixture):
    def setUp(self):
        super().setUp()
        self.synced = []
        patch.object(desktop, "is_wsl", return_value=True).start()
        patch.object(desktop, "sync", side_effect=lambda plan, **kwargs: self.synced.append(plan)).start()
        patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu-26.04"}).start()

    def names(self, plan):
        return [item["name"] for item in plan["add"]]


class DesktopShortcutTests(DesktopFixture):
    """Windows desktop shortcuts (WSL only): created by install, used through `engineer launch`, removed by uninstall."""

    def test_install_creates_the_shortcuts_and_records_their_names(self):
        record = {"units": [], "repos": []}
        choices = {"dev_tools": True, "copilot": True}
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.install_shortcuts(record, choices)
        self.assertEqual(len(self.synced), 1)
        self.assertEqual(record["shortcuts"], sorted(self.names(self.synced[0])))
        self.assertIn("Engineer - Open Forge", record["shortcuts"])
        self.assertEqual(engineer.load_manifest()["shortcuts"], record["shortcuts"])
        self.assertIn(f"--exec {engineer.ROOT / 'engineer'} launch start", self.synced[0]["add"][1]["arguments"])

    def test_rerunning_install_gives_the_same_plan(self):
        record = {"units": [], "repos": []}
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.install_shortcuts(record, {"dev_tools": True, "copilot": False})
            engineer.install_shortcuts(record, {"dev_tools": True, "copilot": False})
        self.assertEqual(self.synced[0], self.synced[1])

    def test_dropping_developer_tools_removes_their_shortcuts_on_the_next_install(self):
        record = {"units": [], "repos": []}
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.install_shortcuts(record, {"dev_tools": True, "copilot": True})
            engineer.install_shortcuts(record, {"dev_tools": False, "copilot": False})
        self.assertNotIn("Engineer - Open Forge", self.names(self.synced[1]))
        self.assertIn("Engineer - Open Forge", self.synced[1]["remove"])
        self.assertIn("Engineer - Copilot on USAi", self.synced[1]["remove"])

    def test_outside_wsl_install_makes_no_shortcuts(self):
        with patch.object(desktop, "is_wsl", return_value=False), contextlib.redirect_stdout(io.StringIO()):
            engineer.install_shortcuts({}, {"dev_tools": True})
        self.assertEqual(self.synced, [])

    def test_a_shortcut_failure_does_not_stop_the_install(self):
        with patch.object(desktop, "sync", side_effect=RuntimeError("no PowerShell")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            engineer.install_shortcuts({}, {"dev_tools": True})
        self.assertIn("Skipped the desktop shortcuts (no PowerShell)", output.getvalue())

    def test_uninstall_removes_exactly_engineers_shortcuts(self):
        names = ["Engineer - Start", "Engineer - Open Forge"]
        self.manifest(shortcuts=names, choices={"dev_tools": True, "copilot": False})
        with contextlib.redirect_stdout(io.StringIO()) as output:
            engineer.uninstall(answers(True), purge=False)
        removal = self.synced[-1]
        self.assertEqual(removal["add"], [])
        self.assertTrue(set(names) <= set(removal["remove"]))
        self.assertTrue(all(name.startswith("Engineer - ") for name in removal["remove"]))
        self.assertIn("desktop shortcuts", output.getvalue())

    def test_uninstall_without_shortcuts_leaves_the_desktop_alone(self):
        self.manifest()
        with contextlib.redirect_stdout(io.StringIO()):
            engineer.uninstall(answers(True), purge=False)
        self.assertEqual(self.synced, [])


class LaunchTests(DesktopFixture):
    def setUp(self):
        super().setUp()
        self.manifest(choices={"dev_tools": True, "copilot": True})
        self.installed_state()
        self.opened = []
        patch.object(engineer, "owned_units", return_value=["engineer-kata.service"]).start()

    def launch(self, action, up=True):
        ensured = []

        def ensure(ports):
            ensured.append(list(ports))
            return up
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = engineer.launch(engineer.build_parser().parse_args(["launch", action]),
                                     open_url=self.opened.append, ensure=ensure)
        return result, ensured, output.getvalue()

    def test_open_forge_starts_the_service_first_and_opens_only_its_page(self):
        result, ensured, _ = self.launch("open-forge")
        self.assertTrue(result)
        self.assertEqual(ensured, [[local_env.FORGE_PORT]])
        self.assertEqual(self.opened, [f"http://127.0.0.1:{local_env.FORGE_PORT}/"])

    def test_every_open_action_uses_the_port_of_its_own_page(self):
        for key, _, url in engineer.dashboard_links():
            with self.subTest(key=key):
                self.opened.clear()
                _, ensured, _ = self.launch(f"open-{key}")
                self.assertEqual(self.opened, [url])
                self.assertEqual(ensured[-1], [int(url.split(":")[2].split("/")[0])])

    def test_start_waits_for_every_service_then_opens_every_page(self):
        _, ensured, output = self.launch("start")
        self.assertEqual(ensured, [engineer.service_ports()])
        self.assertEqual(self.opened, [url for _, _, url in engineer.dashboard_links()])
        self.assertIn("web pages are open", output)

    def test_a_service_that_does_not_come_up_gives_a_clear_message_and_opens_nothing(self):
        result, _, output = self.launch("open-kata", up=False)
        self.assertFalse(result)
        self.assertEqual(self.opened, [])
        self.assertIn("did not finish starting", output)

    def test_an_open_action_for_a_tool_that_is_not_installed_says_how_to_add_it(self):
        self.manifest(choices={"dev_tools": False, "copilot": False})
        result, ensured, output = self.launch("open-forge")
        self.assertFalse(result)
        self.assertEqual(ensured, [])
        self.assertIn("--dev-tools yes", output)

    def test_stop_stops_the_services(self):
        result, _, _ = self.launch("stop")
        self.assertTrue(result)
        self.assertIn(["systemctl", "--user", "stop", "engineer-kata.service"], self.commands)

    def test_pi_and_copilot_start_the_services_then_run_the_assistant(self):
        with patch.object(engineer.copilot_env, "copilot_launch", return_value=(["/x/copilot"], {})):
            for action, program in (("pi", "pi-local.py"), ("copilot", "/x/copilot")):
                with self.subTest(action=action):
                    self.commands.clear()
                    result, ensured, _ = self.launch(action)
                    self.assertTrue(result)
                    self.assertEqual(ensured, [engineer.service_ports()])
                    self.assertTrue(program in " ".join(map(str, self.commands[-1])))

    def test_an_assistant_is_not_started_when_the_services_do_not_come_up(self):
        result, _, output = self.launch("pi", up=False)
        self.assertFalse(result)
        self.assertIn("did not finish starting", output)
        self.assertFalse(any("pi-local.py" in " ".join(map(str, command)) for command in self.commands))

    def test_an_assistant_that_fails_to_start_is_reported(self):
        engineer.run.side_effect = lambda command, **kwargs: subprocess.CompletedProcess(command, 2, "", "")
        result, _, output = self.launch("pi")
        self.assertFalse(result)
        self.assertIn("pi stopped with an error", output)

    def test_a_failed_open_is_reported_and_start_does_not_claim_success(self):
        def broken(url):
            raise RuntimeError("Windows could not open the page")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = engineer.launch(engineer.build_parser().parse_args(["launch", "start"]),
                                     open_url=broken, ensure=lambda ports: True)
        self.assertFalse(result)
        self.assertIn("Windows could not open the page", output.getvalue())
        self.assertNotIn("web pages are open", output.getvalue())

    def test_key_uses_the_hidden_prompt_command(self):
        with patch.object(engineer, "key_command") as key:
            self.launch("key")
        key.assert_called_once()

    def test_install_action_runs_install_without_flags_and_pauses_only_in_main(self):
        with patch.object(engineer, "install", return_value=True) as install:
            result, _, _ = self.launch("install")
        self.assertTrue(result)
        args = install.call_args.args[0]
        self.assertEqual((args.yes, args.copilot, args.dev_tools), (False, None, None))

    def test_a_missing_install_is_reported_not_raised(self):
        engineer.local_env.STATE.joinpath("environment.json").unlink()
        result, _, output = self.launch("start")
        self.assertFalse(result)
        self.assertIn("not installed", output)

    def test_main_waits_for_enter_unless_an_assistant_session_ended_normally(self):
        for action, result, pauses in (("stop", True, 1), ("pi", True, 0), ("pi", False, 1), ("copilot", False, 1)):
            with self.subTest(action=action, result=result), \
                    patch.object(engineer, "launch", return_value=result), \
                    patch.object(engineer, "pause") as pause:
                engineer.main(["launch", action])
            self.assertEqual(pause.call_count, pauses)

    def test_ensure_running_returns_at_once_when_ports_answer(self):
        self.assertTrue(engineer.ensure_running([1, 2], probe=lambda port: True))
        self.assertEqual(self.commands, [])

    def test_ensure_running_starts_units_then_waits_and_gives_up_at_the_deadline(self):
        state = {"up": False}
        sleeps = []
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(engineer.ensure_running(
                [5], probe=lambda port: state["up"], sleep=lambda seconds: (sleeps.append(seconds), state.update(up=True))))
            self.assertFalse(engineer.ensure_running([5], wait=0, probe=lambda port: False, sleep=lambda seconds: None))
        self.assertIn(["systemctl", "--user", "start", "engineer-kata.service"], self.commands)
        self.assertEqual(sleeps, [1])

    def test_launch_takes_no_secret(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            engineer.build_parser().parse_args(["launch", "key", "--key", "x"])


if __name__ == "__main__":
    unittest.main()

import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import accept
import handoff
import local_env
import services


class FacadeTests(unittest.TestCase):
    """`local_env` still serves every name the focused modules define."""

    def test_every_module_name_is_readable_through_the_facade(self):
        for name, module in local_env._OWNERS.items():
            with self.subTest(name):
                self.assertIs(getattr(local_env, name), getattr(module, name))

    def test_no_two_modules_define_the_same_facade_name(self):
        seen = {}
        for module in local_env._MODULES:
            for name in local_env._exported(module):
                with self.subTest(name):
                    self.assertNotIn(name, seen, f"{module.__name__} and {seen.get(name)} both define it")
                seen.setdefault(name, module.__name__)

    def test_unknown_names_are_missing(self):
        with self.assertRaises(AttributeError):
            local_env.no_such_name

    def test_patching_a_moved_name_on_the_facade_is_refused(self):
        with self.assertRaisesRegex(AttributeError, "env_core"):
            local_env.STATE = Path("/elsewhere")


class CommandTableTests(unittest.TestCase):
    """The CLI is one table: every command keeps its name, order, help and exit status."""

    COMMANDS = ("setup", "run", "stop", "status", "accept", "verify-pi-policy", "verify-handoff",
                "set-key", "configure-agentsview-pricing", "configure-private-pi-tracking",
                "configure-tracking", "install-agentsview-service", "agentsview-run",
                "install-roborev-service", "install-pi-extensions", "roborev-run",
                "install-forge-service", "forge-run", "install-kata-service", "list-models",
                "configure-provider", "register", "init-repo", "configure-librarian")

    def test_failing_checks_exit_one_and_clean_runs_exit_zero(self):
        for name, module, target, argv in (("accept", accept, "accept", ["accept"]),
                                           ("verify-pi-policy", accept, "verify_pi_policy", ["verify-pi-policy"]),
                                           ("verify-handoff", handoff, "verify_handoff",
                                            ["verify-handoff", "ws1"])):
            for failures, status in (([], 0), (["check"], 1)):
                with self.subTest(name, failures=failures), \
                        patch.object(module, target, return_value=failures), \
                        patch.object(sys, "argv", ["local_env.py", *argv]):
                    self.assertEqual(local_env.main(), status)

    def test_errors_print_and_exit_one(self):
        with patch.object(services, "stop", side_effect=RuntimeError("boom")), \
                patch.object(sys, "argv", ["local_env.py", "stop"]), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(local_env.main(), 1)
        self.assertEqual(err.getvalue(), "ERROR: boom\n")

    def test_dispatch_passes_parsed_options_to_the_handler(self):
        with patch.object(services, "configure_tracking") as tracking, \
                patch.object(sys, "argv", ["local_env.py", "configure-tracking", "--copilot-dir", "/c",
                                           "--pi-dir", "/p1", "--pi-dir", "/p2",
                                           "--archive-content", "usage"]):
            self.assertEqual(local_env.main(), 0)
        tracking.assert_called_once_with(Path("/c"), [Path("/p1"), Path("/p2")], "usage")


if __name__ == "__main__":
    unittest.main()

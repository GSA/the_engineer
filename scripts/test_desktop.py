import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import desktop
import host_setup

LINKS = [("forge", "Forge", "http://127.0.0.1:18091/"), ("kata", "Kata", "http://127.0.0.1:17777/kata"),
         ("roborev", "roborev", "http://127.0.0.1:17374/reviews"),
         ("agentsview", "AgentsView", "http://127.0.0.1:18080/")]
LAUNCHER = "/home/tester/engineer/engineer"


def make_plan(**override):
    options = {"distro": "Ubuntu-26.04", "launcher": LAUNCHER, "links": LINKS, "copilot": True}
    return desktop.plan(**{**options, **override})


def names(items):
    return [item["name"] for item in items]


class PlanTests(unittest.TestCase):
    def test_every_name_starts_with_the_product_prefix_so_pocket_engineer_shortcuts_never_collide(self):
        plan = make_plan()
        pocket = {"Pi (AI assistant)", "Copilot (AI assistant)", "Update USAi key", "AI usage dashboard"}
        for name in names(plan["add"]) + plan["remove"]:
            self.assertTrue(name.startswith(desktop.SHORTCUT_PREFIX + " - "), name)
            self.assertNotIn(name, pocket)

    def test_a_full_install_gets_every_requested_shortcut(self):
        labels = {name.split(" - ", 1)[1] for name in names(make_plan()["add"])}
        self.assertEqual(labels, {
            "Install or repair", "Start", "Stop", "Open Forge", "Open Kata", "Open roborev",
            "Open AgentsView", "Pi on USAi", "Copilot on USAi", "Update USAi key"})

    def test_each_shortcut_runs_one_launch_action_inside_the_chosen_distro(self):
        by_name = {item["name"]: item for item in make_plan()["add"]}
        item = by_name[f"{desktop.SHORTCUT_PREFIX} - Open Kata"]
        self.assertEqual(item["target"], r"%SystemRoot%\System32\wsl.exe")
        self.assertEqual(item["arguments"], f"-d Ubuntu-26.04 --cd ~ --exec {LAUNCHER} launch open-kata")
        actions = {item["arguments"].rsplit(" ", 1)[1] for item in by_name.values()}
        self.assertEqual(actions, {"install", "start", "stop", "open-forge", "open-kata", "open-roborev",
                                   "open-agentsview", "pi", "copilot", "key"})

    def test_paths_with_spaces_are_quoted_for_wsl(self):
        item = make_plan(launcher="/home/a b/engineer/engineer")["add"][0]
        self.assertIn('--exec "/home/a b/engineer/engineer" launch', item["arguments"])

    def test_without_developer_tools_only_the_usage_dashboard_is_offered(self):
        plan = make_plan(links=LINKS[3:], copilot=False)
        labels = {name.split(" - ", 1)[1] for name in names(plan["add"])}
        self.assertEqual(labels, {"Install or repair", "Start", "Stop", "Open AgentsView", "Pi on USAi",
                                  "Update USAi key"})
        removed = {name.split(" - ", 1)[1] for name in plan["remove"]}
        self.assertEqual(removed, {"Open Forge", "Open Kata", "Open roborev", "Copilot on USAi"})

    def test_names_recorded_by_an_earlier_run_are_removed_when_they_no_longer_apply(self):
        old = f"{desktop.SHORTCUT_PREFIX} - Old name"
        plan = make_plan(previous=[old, names(make_plan()["add"])[0]])
        self.assertIn(old, plan["remove"])
        self.assertEqual(len(set(plan["remove"]) & set(names(plan["add"]))), 0)

    def test_nothing_secret_is_placed_in_a_shortcut(self):
        text = json.dumps(make_plan())
        for word in ("key=", "token", "secret", "password"):
            self.assertNotIn(word, text.lower())


class WslDetectionTests(unittest.TestCase):
    def test_desktop_uses_the_one_wsl_check_that_reads_the_kernel_not_the_environment(self):
        self.assertIs(desktop.is_wsl, host_setup.is_wsl)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        self.calls = []

        def fake_run(command, **kwargs):
            spec = Path(command[command.index("-Spec") + 1][2:]) if "-Spec" in command else None
            self.calls.append((command, kwargs, json.loads(spec.read_text(encoding="utf-8-sig")) if spec else None))
            return subprocess.CompletedProcess(command, 0, "", "")
        self.fake_run = fake_run
        patch.object(desktop, "is_wsl", return_value=True).start()
        patch.object(desktop, "find_powershell", return_value="/mnt/c/ps/powershell.exe").start()
        patch.object(desktop, "to_windows_path", side_effect=lambda path: "W:" + str(path)).start()

    def test_sync_runs_the_vendored_script_with_the_plan_and_no_extra_arguments_from_user_text(self):
        plan = make_plan()
        desktop.sync(plan, run=self.fake_run)
        command, kwargs, spec = self.calls[0]
        self.assertEqual(command[0], "/mnt/c/ps/powershell.exe")
        self.assertIn(f"W:{desktop.ROOT / desktop.SCRIPT}", command)
        self.assertNotIn("-Folder", command)
        self.assertEqual(spec, plan)
        self.assertEqual(kwargs.get("check"), False)

    def test_sync_can_write_to_another_folder(self):
        desktop.sync(make_plan(), folder="C:\\Temp\\x", run=self.fake_run)
        command = self.calls[0][0]
        self.assertEqual(command[command.index("-Folder") + 1], "C:\\Temp\\x")

    def test_a_failing_script_is_reported_in_plain_words(self):
        failing = lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "Not a usable shortcut name: 'x'")
        with self.assertRaisesRegex(RuntimeError, "Not a usable shortcut name"):
            desktop.sync(make_plan(), run=failing)

    def test_outside_wsl_sync_says_what_is_needed(self):
        with patch.object(desktop, "is_wsl", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "WSL on Windows"):
            desktop.sync(make_plan(), run=self.fake_run)
        self.assertEqual(self.calls, [])

    def test_the_temporary_plan_file_is_removed_afterwards(self):
        desktop.sync(make_plan(), run=self.fake_run)
        spec = next(arg for arg in self.calls[0][0] if arg.startswith("W:") and arg.endswith(".json"))[2:]
        self.assertFalse(Path(spec).exists())


class VendoredScriptTests(unittest.TestCase):
    def test_the_vendored_copy_matches_the_pinned_pocket_engineer_source(self):
        script = (desktop.ROOT / desktop.SCRIPT).read_bytes().replace(b"\r\n", b"\n")
        pin = (desktop.ROOT / "windows/shortcuts.source").read_text()
        digest = next(line.split()[-1] for line in pin.splitlines() if line.startswith("sha256:"))
        self.assertEqual(hashlib.sha256(script).hexdigest(), digest)
        self.assertIn("GSA/pocket-engineer", pin)


class OpenUrlTests(unittest.TestCase):
    def test_a_browser_that_cannot_be_started_is_reported_with_the_address(self):
        failing = lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "No application is associated")
        with patch.object(desktop, "find_powershell", return_value="powershell.exe"), \
                self.assertRaisesRegex(RuntimeError, r"could not open http://127.0.0.1:1/ \(No application"):
            desktop.open_url("http://127.0.0.1:1/", run=failing)

    def test_a_started_browser_is_quiet(self):
        ok = lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", "")
        with patch.object(desktop, "find_powershell", return_value="powershell.exe"):
            desktop.open_url("http://127.0.0.1:1/", run=ok)


class WindowsPathTests(unittest.TestCase):
    def test_find_powershell_prefers_the_path_then_the_windows_folder(self):
        with patch.object(desktop.shutil, "which", return_value="/x/powershell.exe"):
            self.assertEqual(desktop.find_powershell(), "/x/powershell.exe")
        with patch.object(desktop.shutil, "which", return_value=None), \
                patch.object(desktop, "POWERSHELL_FALLBACK", Path("/nonexistent/powershell.exe")), \
                self.assertRaisesRegex(RuntimeError, "PowerShell"):
            desktop.find_powershell()


if __name__ == "__main__":
    unittest.main()

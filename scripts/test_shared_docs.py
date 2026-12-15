#!/usr/bin/env python3
"""Tests for the shared-docs and rebase-needed preflight checks (the_engineer#a96f)."""

import json
from pathlib import Path
import tempfile
import unittest

import shared_docs
from test_workflow_gates import FakeProbes, init_temp_repo, load_module, run_git

LONG = "".join(f"line {n}\n" for n in range(100))
WORKSPACE_ENV = {"KENN_FORGE_RUNTIME_SESSION_KEY": "abc123_session"}


class SharedDocsPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = init_temp_repo(Path(self.tmp.name))
        (self.repo / "README.md").write_text(LONG, encoding="utf-8")
        run_git(self.repo, "commit", "-q", "-am", "Longer readme")
        run_git(self.repo, "switch", "-q", "-c", "feature/x")
        self.gates = load_module()

    def commit(self, message="Change"):
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", message)

    def check(self, name, environ=None):
        head = run_git(self.repo, "rev-parse", "HEAD")
        job = {"id": 1, "git_ref": head[:12], "status": "done", "job_type": "range", "verdict": "P", "closed": True}
        report = self.gates.run_preflight(self.repo, base="main", environ=environ or {},
                                          probes=FakeProbes([job]))
        return next(item for item in report["checks"] if item["name"] == name), report

    def test_new_doc_file_passes(self):
        (self.repo / "context").mkdir(exist_ok=True)
        (self.repo / "context" / "new-capability.md").write_text(LONG * 3, encoding="utf-8")
        self.commit()
        item, _ = self.check("shared-docs")
        self.assertEqual(item["status"], "pass")

    def test_one_line_edit_passes(self):
        (self.repo / "README.md").write_text(LONG.replace("line 5\n", "line five\n"), encoding="utf-8")
        self.commit()
        item, _ = self.check("shared-docs")
        self.assertEqual(item["status"], "pass")
        self.assertIn("README.md +1/-1", item["detail"])

    def test_section_rewrite_warns_with_steps(self):
        (self.repo / "README.md").write_text("rewritten\n" + LONG[200:], encoding="utf-8")
        self.commit()
        item, report = self.check("shared-docs")
        self.assertEqual(item["status"], "warn")
        self.assertIn("lines removed", item["detail"])
        self.assertTrue(report["ready"])
        self.assertTrue(any("new file" in step for step in report["next_steps"]))
        self.assertTrue(any("Restore" in step or "main's text" in step for step in report["next_steps"]))

    def test_large_pure_addition_warns_on_changed_lines(self):
        (self.repo / "README.md").write_text(LONG + LONG, encoding="utf-8")
        self.commit()
        item, _ = self.check("shared-docs")
        self.assertEqual(item["status"], "warn")
        self.assertIn("lines changed", item["detail"])

    def test_non_doc_and_unlisted_files_are_ignored(self):
        (self.repo / "tool.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "NOTES.md").write_text("notes\n", encoding="utf-8")
        self.commit()
        item, _ = self.check("shared-docs")
        self.assertEqual(item["status"], "pass")

    def test_status_edit_fails_only_in_a_workspace(self):
        (self.repo / "context" / "status.md").write_text("# Status\nDone.\n", encoding="utf-8")
        self.commit()
        item, report = self.check("shared-docs", WORKSPACE_ENV)
        self.assertEqual(item["status"], "fail")
        self.assertFalse(report["ready"])
        self.assertTrue(any("status.md" in step and "Kata" in step for step in report["next_steps"]))
        outside, _ = self.check("shared-docs")
        self.assertEqual(outside["status"], "pass")

    def test_status_edit_fails_with_a_backticked_override_id_and_no_runtime_key(self):
        (self.repo / "AGENTS.override.md").write_text("- Workspace ID: `ws1`\n", encoding="utf-8")
        (self.repo / "context" / "status.md").write_text("# Status\nDone.\n", encoding="utf-8")
        run_git(self.repo, "add", "-f", "AGENTS.override.md")
        self.commit()
        item, _ = self.check("shared-docs")
        self.assertEqual(item["status"], "fail")

    def test_repo_config_extends_paths_and_limits(self):
        (self.repo / "CHANGELOG.md").write_text(LONG, encoding="utf-8")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "Changelog on main")
        run_git(self.repo, "branch", "-f", "main", "HEAD")
        (self.repo / "CHANGELOG.md").write_text(LONG.replace("line 1\n", "one\n"), encoding="utf-8")
        (self.repo / shared_docs.CONFIG_FILE).write_text(
            json.dumps({"paths": ["CHANGELOG.md"], "max_changed": 1}), encoding="utf-8")
        self.commit()
        item, _ = self.check("shared-docs")
        self.assertEqual(item["status"], "warn")
        self.assertIn("CHANGELOG.md", item["detail"])

    def test_invalid_config_falls_back_to_defaults_with_a_warning(self):
        (self.repo / shared_docs.CONFIG_FILE).write_text("{not json", encoding="utf-8")
        self.commit()
        item, _ = self.check("shared-docs")
        self.assertEqual(item["status"], "warn")
        self.assertIn(shared_docs.CONFIG_FILE, item["detail"])

    def move_main(self, name="README.md", text=None):
        run_git(self.repo, "switch", "-q", "main")
        (self.repo / name).write_text(text or "changed on main\n", encoding="utf-8")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "Move main")
        run_git(self.repo, "switch", "-q", "feature/x")

    def test_rebase_needed_warns_when_a_touched_file_changed_on_base(self):
        (self.repo / "README.md").write_text(LONG.replace("line 5\n", "line five\n"), encoding="utf-8")
        self.commit()
        self.move_main("README.md", LONG.replace("line 90\n", "ninety\n"))
        item, report = self.check("rebase-needed")
        self.assertEqual(item["status"], "warn")
        self.assertIn("README.md", item["detail"])
        self.assertTrue(report["ready"])
        self.assertTrue(any("Update the branch" in step for step in report["next_steps"]))

    def test_rebase_needed_passes_when_behind_but_files_are_disjoint(self):
        (self.repo / "tool.py").write_text("x = 1\n", encoding="utf-8")
        self.commit()
        self.move_main("other.txt", "o\n")
        item, _ = self.check("rebase-needed")
        self.assertEqual(item["status"], "pass")

    def test_rebase_needed_passes_when_up_to_date(self):
        (self.repo / "tool.py").write_text("x = 1\n", encoding="utf-8")
        self.commit()
        item, _ = self.check("rebase-needed")
        self.assertEqual(item["status"], "pass")


class AssessTests(unittest.TestCase):
    def test_new_files_and_unlisted_paths_are_not_reported(self):
        config, _ = shared_docs.load_config(Path("/nonexistent"))
        entries = [("README.md", 500, 0, True), ("src/a.py", 90, 90, False), ("notes/y.md", 90, 90, False)]
        self.assertEqual(shared_docs.assess(entries, config), [])

    def test_nested_docs_are_shared(self):
        config, _ = shared_docs.load_config(Path("/nonexistent"))
        self.assertEqual(len(shared_docs.assess([("docs/x/y.md", 0, 30, False)], config)), 1)

    def test_thresholds_are_inclusive_limits(self):
        config, _ = shared_docs.load_config(Path("/nonexistent"))
        at_limit = shared_docs.assess([("README.md", 40, 20, False)], config)[0]
        over = shared_docs.assess([("README.md", 0, 21, False)], config)[0]
        self.assertEqual(at_limit["level"], "pass")
        self.assertEqual(over["level"], "warn")


if __name__ == "__main__":
    unittest.main()

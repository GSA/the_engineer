#!/usr/bin/env python3
"""Tests for eval_rtk_savings.py; the end-to-end class runs only with the pinned rtk-oss binary."""

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import eval_rtk_savings as evaluation

HERE = Path(__file__).resolve().parent
REAL_RTK = evaluation.DEFAULT_RTK


def fake_rtk(directory, body):
    path = Path(directory) / "rtk"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class MeasurementTests(unittest.TestCase):
    def test_tokens_round_up_quarter_bytes(self):
        self.assertEqual([evaluation.estimate_tokens(n) for n in (0, 1, 4, 5, 400)], [0, 1, 1, 2, 100])

    def test_reduction_is_a_percentage_of_raw_bytes(self):
        self.assertEqual(evaluation.reduction_percent(200, 50), 75.0)
        self.assertEqual(evaluation.reduction_percent(0, 0), 0.0)
        self.assertEqual(evaluation.reduction_percent(100, 150), -50.0)

    def test_summary_flags_lost_exit_codes_and_facts(self):
        base = {"status": "rewritten", "raw_bytes": 100, "rtk_bytes": 40, "raw_tokens": 25, "rtk_tokens": 10,
                "exit_preserved": True, "facts_retained": True}
        good = evaluation.summarize([base, {**base, "status": "skipped"}])
        self.assertEqual((good["ran"], good["skipped"], good["reduction_pct"]), (1, 1, 60.0))
        self.assertTrue(good["exit_codes_preserved"] and good["key_facts_retained"])
        self.assertFalse(evaluation.summarize([{**base, "exit_preserved": False}])["exit_codes_preserved"])
        self.assertFalse(evaluation.summarize([{**base, "facts_retained": False}])["key_facts_retained"])

    def test_environment_disables_telemetry_and_keeps_state_private(self):
        with tempfile.TemporaryDirectory() as directory:
            env = evaluation.fixture_environment(Path(directory))
        self.assertEqual(env["RTK_TELEMETRY_DISABLED"], "1")
        for name in ("RTK_DB_PATH", "HOME", "XDG_DATA_HOME", "TMPDIR"):
            self.assertTrue(env[name].startswith(directory), name)


class RewriteTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.env = {"PATH": os.environ["PATH"]}

    def test_exit_zero_and_three_are_rewrites_and_other_exits_are_not(self):
        for status, expected in ((0, "rtk git status"), (3, "rtk git status"), (1, None), (2, None)):
            with self.subTest(status=status):
                rtk = fake_rtk(self.directory.name, f'[ {status} -le 3 ] && echo "rtk $3"; exit {status}\n')
                self.assertEqual(evaluation.rtk_rewrite(rtk, "git status", self.env),
                                 (expected, status))

    def test_an_unchanged_command_is_not_a_rewrite(self):
        rtk = fake_rtk(self.directory.name, 'printf "%s\\n" "$3"\n')
        self.assertEqual(evaluation.rtk_rewrite(rtk, "rtk git status", self.env)[0], None)


class PassThroughTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.rtk = fake_rtk(self.root, "exit 1\n")  # never rewrites
        self.env = {"PATH": os.environ["PATH"]}

    def evaluate(self, case):
        return evaluation.evaluate_case(case, self.rtk, self.root, self.env, runs=1)

    def test_an_unfiltered_command_with_its_expected_exit_and_facts_passes(self):
        result = self.evaluate(evaluation.Case("ok", "echo fact-one; exit 1", ["fact-one"], expect_exit=1))
        self.assertEqual(result["status"], "pass-through")
        self.assertTrue(result["exit_preserved"] and result["facts_retained"])

    def test_an_unexpected_exit_code_fails_the_report(self):
        result = self.evaluate(evaluation.Case("bad exit", "echo fact-one; exit 127", ["fact-one"], expect_exit=0))
        self.assertFalse(result["exit_preserved"])
        self.assertFalse(evaluation.summarize([result])["exit_codes_preserved"])

    def test_a_missing_fact_fails_the_report(self):
        result = self.evaluate(evaluation.Case("bad fact", "echo other", ["fact-one"], expect_exit=0))
        self.assertEqual(result["missing_facts"], ["fact-one"])
        self.assertFalse(evaluation.summarize([result])["key_facts_retained"])


class SessionScanTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def write(self, relative, commands):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"type": "message", "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": "c", "name": "bash", "arguments": {"command": command}}]}})
            for command in commands]
        lines.append(json.dumps({"type": "message", "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": "r", "name": "read", "arguments": {"path": "x"}}]}}))
        lines.append("not json")
        path.write_text("\n".join(lines) + "\n")
        return path

    def test_only_bash_calls_are_read_and_sensitive_paths_are_never_entered(self):
        kept = self.write("pi/--repo--/session.jsonl", ["git status", "echo hi"])
        self.write("pi/--restricted-corpus--/secret.jsonl", ["git log"])
        self.write("pi/--repo--/private-librarian-notes.jsonl", ["git diff"])
        self.write("pi/--customer-instance--/secret.jsonl", ["git status"])
        self.assertEqual(evaluation.session_files(self.root, skip_parts=("customer-instance",)), [kept])
        self.assertEqual(list(evaluation.bash_commands(kept)), ["git status", "echo hi"])

    def test_a_sensitive_root_or_configured_denylist_root_is_refused(self):
        with self.assertRaisesRegex(ValueError, "restricted"):
            evaluation.session_files(self.root / "restricted-sessions")
        with patch.dict(os.environ, {"ENGINEER_RTK_SKIP_PATH_PARTS": "custom-cui,internal-instance"}):
            with self.assertRaisesRegex(ValueError, "custom-cui"):
                evaluation.session_files(self.root / "custom-cui-sessions")

    def test_scan_counts_rewritable_commands_by_program_without_running_them(self):
        marker = self.root / "executed"
        self.write("s.jsonl", ["git status", f"touch {marker}", "git status"])
        rtk = fake_rtk(self.directory.name, 'case "$3" in git*) echo "rtk $3"; exit 3;; esac; exit 1\n')
        report = evaluation.scan_sessions(rtk, self.root)
        self.assertEqual((report["bash_calls"], report["eligible"], report["eligible_pct"]), (3, 2, 66.7))
        self.assertEqual(report["top_programs"], [("git", 2)])
        self.assertFalse(marker.exists())
        self.assertNotIn("touch", json.dumps(report))


class CommandLineTests(unittest.TestCase):
    def test_missing_binary_exits_two(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(evaluation.main(["--rtk", "/nonexistent/rtk"]), 2)
        self.assertIn("rtk-oss", err.getvalue())


@unittest.skipUnless(REAL_RTK.is_file() and os.access(REAL_RTK, os.X_OK),
                     "run scripts/bootstrap-toolchains.sh for the pinned rtk-oss binary")
class RealRtkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = evaluation.run_suite(REAL_RTK.resolve(), runs=1)

    def test_pinned_apache_edition_is_the_one_measured(self):
        self.assertEqual(self.report["rtk"], f"rtk {evaluation.RTK_VERSION}")

    def test_savings_keep_exit_codes_and_key_facts(self):
        summary = self.report["summary"]
        self.assertTrue(summary["exit_codes_preserved"], self.report["results"])
        self.assertTrue(summary["key_facts_retained"], self.report["results"])
        self.assertGreater(summary["rewritten"], 0)
        self.assertGreater(summary["reduction_pct"], 20.0)

    def test_failing_tests_stay_nonzero_with_their_failure_text(self):
        failing = [item for item in self.report["results"] if "failing" in item["name"]
                   and item["status"] != "skipped"]
        self.assertTrue(failing)
        for item in failing:
            self.assertEqual((item["raw_exit"], item["rtk_exit"]), (1, 1), item["name"])
            self.assertTrue(item["facts_retained"], item)

    def test_output_bytes_are_deterministic(self):
        again = evaluation.run_suite(REAL_RTK.resolve(), runs=1)
        sizes = lambda report: [(i["name"], i.get("raw_bytes"), i.get("rtk_bytes")) for i in report["results"]]
        self.assertEqual(sizes(again), sizes(self.report))

    def test_json_report_round_trips(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = evaluation.main(["--rtk", str(REAL_RTK), "--runs", "1", "--json"])
        self.assertEqual(code, 0)
        self.assertIn("summary", json.loads(out.getvalue()))


if __name__ == "__main__":
    unittest.main()

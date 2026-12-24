#!/usr/bin/env python3
"""Behavioral tests for prompt, temporary-plan, review, and publication gates (mpew)."""

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import unittest.mock

import handoff

from script_loader import load_script

HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE / "workflow-gates.py"


def load_module():
    if not MODULE_PATH.is_file():
        raise FileNotFoundError(f"Missing implementation module: {MODULE_PATH}")
    return load_script("workflow-gates.py")


def run_git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
         text=True,
        capture_output=True,
    )
    return proc.stdout.strip()


def init_temp_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, "init", "-b", "main")
    run_git(repo, "config", "user.name", "Synthetic Tester")
    run_git(repo, "config", "user.email", "synthetic@example.invalid")
    (repo / ".gitignore").write_text(".local/\n", encoding="utf-8")
    (repo / "README.md").write_text("# Synthetic Repo\n", encoding="utf-8")
    (repo / "context").mkdir(parents=True, exist_ok=True)
    (repo / "context" / "status.md").write_text("# Status\n", encoding="utf-8")
    (repo / "context" / "prompt-drafts").mkdir(parents=True, exist_ok=True)
    (repo / "context" / "prompt-drafts" / "jira-refinement.example.md").write_text(
        "# Draft-only refinement example\n",
        encoding="utf-8",
    )
    run_git(repo, "add", ".gitignore", "README.md", "context/status.md", "context/prompt-drafts/jira-refinement.example.md")
    run_git(repo, "commit", "-m", "Initial baseline")
    return repo


class TemporaryPlanGateTests(unittest.TestCase):
    def test_blocks_staged_and_untracked_local_plans(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_temp_repo(Path(tmp))
            local_plan = repo / ".local" / "plans" / "2026-10-30-working.md"
            local_plan.parent.mkdir(parents=True, exist_ok=True)
            local_plan.write_text("# Working plan\n", encoding="utf-8")

            verdict = gates.check_temporary_plans(repo, base_ref="main")
            self.assertFalse(verdict["allowed"])
            self.assertIn(".local/plans/2026-10-30-working.md", verdict["violations"])

            local_plan.unlink()
            clean = gates.check_temporary_plans(repo, base_ref="main")
            self.assertTrue(clean["allowed"])
            self.assertEqual(clean["violations"], [])

    def test_blocks_force_staged_local_plan_even_when_unlinked_from_working_tree(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_temp_repo(Path(tmp))
            local_plan = repo / ".local" / "plans" / "2026-10-30-staged-only.md"
            local_plan.parent.mkdir(parents=True, exist_ok=True)
            local_plan.write_text("# Force-staged plan\n", encoding="utf-8")
            run_git(repo, "add", "-f", ".local/plans/2026-10-30-staged-only.md")
            local_plan.unlink()

            verdict = gates.check_temporary_plans(repo, base_ref="main")
            self.assertFalse(verdict["allowed"])
            self.assertIn(".local/plans/2026-10-30-staged-only.md", verdict["staged_violations"])

    def test_rejects_invalid_base_ref_or_non_git_repo(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            non_repo = Path(tmp) / "not-a-repo"
            non_repo.mkdir()
            with self.assertRaises(gates.GateError):
                gates.check_temporary_plans(non_repo, base_ref="main")

            repo = init_temp_repo(Path(tmp))
            with self.assertRaises(gates.GateError):
                gates.check_temporary_plans(repo, base_ref="nonexistent-base-ref")

    def test_blocks_already_tracked_superpowers_plan_in_branch_diff(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_temp_repo(Path(tmp))
            run_git(repo, "checkout", "-b", "kenn-forge/kata/synthetic")
            tracked_plan = repo / "docs" / "superpowers" / "plans" / "2026-10-30-synthetic.md"
            tracked_plan.parent.mkdir(parents=True, exist_ok=True)
            tracked_plan.write_text("# Committed plan artifact\n", encoding="utf-8")
            run_git(repo, "add", "docs/superpowers/plans/2026-10-30-synthetic.md")

            staged_verdict = gates.check_temporary_plans(repo, base_ref="main")
            self.assertFalse(staged_verdict["allowed"])
            self.assertIn("docs/superpowers/plans/2026-10-30-synthetic.md", staged_verdict["staged_violations"])

            run_git(repo, "commit", "-m", "Accidental plan commit")
            branch_verdict = gates.check_temporary_plans(repo, base_ref="main")
            self.assertFalse(branch_verdict["allowed"])
            self.assertIn("docs/superpowers/plans/2026-10-30-synthetic.md", branch_verdict["branch_violations"])

            run_git(repo, "rm", "docs/superpowers/plans/2026-10-30-synthetic.md")
            run_git(repo, "commit", "-m", "Remove temporary plan before delivery")
            cleaned = gates.check_temporary_plans(repo, base_ref="main")
            self.assertTrue(cleaned["allowed"])

    def test_preserves_durable_docs_and_inactive_prompt_drafts(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_temp_repo(Path(tmp))
            run_git(repo, "checkout", "-b", "kenn-forge/kata/synthetic")
            (repo / "README.md").write_text("# Synthetic Repo\n\nShipped usage.\n", encoding="utf-8")
            (repo / "context" / "status.md").write_text("# Status\n\nUpdated milestone.\n", encoding="utf-8")
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "plan_spec_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            run_git(repo, "add", "README.md", "context/status.md", "src/plan_spec_helper.py")
            run_git(repo, "commit", "-m", "Update durable docs and code with plan/spec in filename")

            verdict = gates.check_temporary_plans(repo, base_ref="main")
            self.assertTrue(verdict["allowed"])
            self.assertEqual(verdict["violations"], [])
            self.assertTrue((repo / "context" / "prompt-drafts" / "jira-refinement.example.md").is_file())


class PublicationAndReviewGateTests(unittest.TestCase):
    def test_roborev_surface_blocks_all_mutations_and_publication(self):
        gates = load_module()
        for action in ("commit", "amend", "push_branch", "push_main", "pr_create", "pr_merge"):
            verdict = gates.evaluate_publication_gate(action, surface="roborev_review")
            self.assertFalse(verdict["allowed"], f"Expected roborev_review to block {action}")

    def test_private_pi_allows_local_commit_and_requires_owner_approval_for_push_and_pr(self):
        gates = load_module()
        commit_ok = gates.evaluate_publication_gate("commit", surface="private_pi", plans_clean=True)
        self.assertTrue(commit_ok["allowed"])

        push_blocked = gates.evaluate_publication_gate(
            "push_branch",
            surface="private_pi",
            plans_clean=True,
            owner_approved=False,
        )
        self.assertFalse(push_blocked["allowed"])

        push_approved = gates.evaluate_publication_gate(
            "push_branch",
            surface="private_pi",
            plans_clean=True,
            owner_approved=True,
        )
        self.assertTrue(push_approved["allowed"])

    def test_blocks_amend_of_reviewed_commit_and_requires_additive_fix(self):
        gates = load_module()
        amend_blocked = gates.evaluate_publication_gate(
            "amend",
            surface="forge_workspace",
            commit_sha="abc1234",
            reviewed_commits=["abc1234"],
        )
        self.assertFalse(amend_blocked["allowed"])
        self.assertIn("additive", amend_blocked["reason"])

    def test_blocks_publication_until_in_scope_findings_resolved_and_skipped_findings_justified(self):
        gates = load_module()
        unresolved = gates.evaluate_publication_gate(
            "push_branch",
            surface="forge_workspace",
            plans_clean=True,
            findings=[
                {"id": "F1", "in_scope": True, "confirmed": True, "disposition": "open"},
            ],
        )
        self.assertFalse(unresolved["allowed"])
        self.assertIn("F1", unresolved["reason"])

        unjustified_skip = gates.evaluate_publication_gate(
            "push_branch",
            surface="forge_workspace",
            plans_clean=True,
            findings=[
                {"id": "F2", "in_scope": False, "confirmed": False, "disposition": "skipped_invalid", "evidence": ""},
            ],
        )
        self.assertFalse(unjustified_skip["allowed"])
        self.assertIn("F2", unjustified_skip["reason"])

        resolved = gates.evaluate_publication_gate(
            "push_branch",
            surface="forge_workspace",
            plans_clean=True,
            findings=[
                {
                    "id": "F1",
                    "in_scope": True,
                    "confirmed": True,
                    "disposition": "fixed",
                    "fix_commit": "def5678",
                },
                {
                    "id": "F2",
                    "in_scope": False,
                    "confirmed": False,
                    "disposition": "skipped_invalid",
                    "evidence": "Checked synthetic_counter.py:42; negative step already rejected before addition.",
                },
            ],
        )
        self.assertTrue(resolved["allowed"])

    def test_human_merge_and_main_push_control(self):
        gates = load_module()
        agent_merge = gates.evaluate_publication_gate(
            "pr_merge",
            surface="forge_workspace",
            plans_clean=True,
            targets_registered=True,
            owner_approved=True,
            human_operator=False,
        )
        self.assertFalse(agent_merge["allowed"])
        self.assertIn("human", agent_merge["reason"])

        agent_main_push = gates.evaluate_publication_gate(
            "push_main",
            surface="forge_workspace",
            branch="main",
            plans_clean=True,
            owner_approved=True,
            human_operator=False,
        )
        self.assertFalse(agent_main_push["allowed"])

        human_merge = gates.evaluate_publication_gate(
            "pr_merge",
            surface="forge_workspace",
            plans_clean=True,
            targets_registered=True,
            human_operator=True,
        )
        self.assertTrue(human_merge["allowed"])


class PublicationCliTests(unittest.TestCase):
    def test_cli_check_publication_reports_blocked_actions_with_exit_2(self):
        gates = load_module()
        for args in (
            ["--action", "amend", "--surface", "forge_workspace",
             "--commit-sha", "abc1234", "--reviewed-commit", "abc1234"],
            ["--action", "push_branch", "--surface", "forge_workspace",
             "--findings-json",
             json.dumps([{"id": "F1", "in_scope": True, "confirmed": True, "disposition": "open"}])],
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = gates.main(["check-publication", *args])
            self.assertEqual(code, 2, args)
            self.assertFalse(json.loads(out.getvalue())["allowed"])


class FakeProbes:
    """Replaces every outside read of the preflight (roborev, Kata, Forge)."""

    def __init__(self, jobs=(), task=None, health=None, forge=None, roborev_error=None):
        self.jobs = list(jobs)
        self.task = task
        self.health = health or ({"name": "kata-daemon", "ok": True, "detail": "up"},
                                 {"name": "kata-project", "ok": True, "detail": "proj"})
        self.forge = forge or {}
        self.roborev_error = roborev_error

    def roborev_jobs(self, repo, branch):
        if self.roborev_error:
            raise RuntimeError(self.roborev_error)
        return self.jobs

    def kata_show(self, ref, repo):
        if self.task is None:
            raise RuntimeError("issue not found")
        return self.task

    def kata_health(self, repo):
        return self.health

    def forge_get(self, path):
        if path not in self.forge:
            raise OSError(f"no fake for {path}")
        return self.forge[path]


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = init_temp_repo(Path(self.tmp.name))
        run_git(self.repo, "switch", "-q", "-c", "feature/x")
        (self.repo / "src.py").write_text("print('x')\n", encoding="utf-8")
        run_git(self.repo, "add", "src.py")
        run_git(self.repo, "commit", "-q", "-m", "Add source")
        self.head = run_git(self.repo, "rev-parse", "HEAD")
        self.gates = load_module()

    def job(self, **overrides):
        job = {"id": 7, "git_ref": f"{self.head[:12]}", "status": "done", "job_type": "range",
               "verdict": "P", "closed": True}
        return {**job, **overrides}

    def preflight(self, probes=None, **kwargs):
        kwargs.setdefault("base", "main")
        kwargs.setdefault("environ", {})
        return self.gates.run_preflight(self.repo, probes=probes or FakeProbes([self.job()]), **kwargs)

    def statuses(self, report):
        return {item["name"]: item["status"] for item in report["checks"]}

    def test_clean_reviewed_feature_branch_is_ready(self):
        report = self.preflight()
        statuses = self.statuses(report)
        self.assertEqual(report["schema"], "engineer.preflight/v1")
        self.assertEqual(report["branch"], "feature/x")
        self.assertEqual(statuses["git-branch"], "pass")
        self.assertEqual(statuses["git-worktree"], "pass")
        self.assertEqual(statuses["git-base"], "pass")
        self.assertEqual(statuses["temporary-plans"], "pass")
        self.assertEqual(statuses["review"], "pass")
        self.assertEqual(statuses["kata-task"], "skip")
        self.assertEqual(statuses["forge-workspace"], "skip")
        self.assertTrue(report["ready"], report)
        self.assertEqual(report["next_steps"].count(""), 0)

    def test_main_branch_is_blocked_with_a_feature_branch_step(self):
        run_git(self.repo, "switch", "-q", "main")
        report = self.preflight()
        self.assertFalse(report["ready"])
        self.assertEqual(self.statuses(report)["git-branch"], "fail")
        self.assertTrue(any("feature branch" in step for step in report["next_steps"]))

    def test_dirty_worktree_and_unpushed_work_are_reported(self):
        (self.repo / "scratch.txt").write_text("x", encoding="utf-8")
        report = self.preflight()
        self.assertFalse(report["ready"])
        self.assertEqual(self.statuses(report)["git-worktree"], "fail")

    def test_branch_with_no_commits_ahead_is_blocked(self):
        run_git(self.repo, "reset", "-q", "--hard", "main")
        report = self.preflight(probes=FakeProbes([self.job(git_ref=run_git(self.repo, "rev-parse", "HEAD")[:12])]))
        self.assertEqual(self.statuses(report)["git-base"], "fail")

    def test_branch_behind_base_warns_without_blocking(self):
        run_git(self.repo, "switch", "-q", "main")
        (self.repo / "other.txt").write_text("o", encoding="utf-8")
        run_git(self.repo, "add", "other.txt")
        run_git(self.repo, "commit", "-q", "-m", "Move main")
        run_git(self.repo, "switch", "-q", "feature/x")
        report = self.preflight()
        self.assertEqual(self.statuses(report)["git-base"], "warn")
        self.assertTrue(report["ready"])

    def test_missing_base_falls_back_to_main_with_a_note(self):
        report = self.preflight(base="origin/nope")
        self.assertEqual(report["base"], "main")
        base = next(item for item in report["checks"] if item["name"] == "git-base")
        self.assertIn("origin/nope", base["detail"])
        self.assertEqual(base["status"], "warn")

    def test_temporary_plan_blocks_delivery(self):
        plans = self.repo / ".local" / "plans"
        plans.mkdir(parents=True)
        (plans / "plan.md").write_text("# plan\n", encoding="utf-8")
        report = self.preflight()
        self.assertFalse(report["ready"])
        self.assertEqual(self.statuses(report)["temporary-plans"], "fail")
        self.assertIn(".local/plans/plan.md", next(
            item["detail"] for item in report["checks"] if item["name"] == "temporary-plans"))

    def test_review_states(self):
        cases = {
            "none": (FakeProbes([]), "fail"),
            "older commit only": (FakeProbes([self.job(git_ref="0" * 12)]), "warn"),
            "queued for head": (FakeProbes([self.job(status="queued")]), "warn"),
            "open findings": (FakeProbes([self.job(verdict="F", closed=False)]), "fail"),
            "resolved findings": (FakeProbes([self.job(verdict="F", closed=True)]), "pass"),
            "fix job only": (FakeProbes([self.job(job_type="fix")]), "fail"),
            "task job only": (FakeProbes([self.job(job_type="task")]), "fail"),
            "open findings on an earlier commit": (FakeProbes([
                self.job(id=3, git_ref="0" * 12, verdict="F", closed=False), self.job()]), "fail"),
            "resolved earlier findings": (FakeProbes([
                self.job(id=3, git_ref="0" * 12, verdict="F", closed=True), self.job()]), "pass"),
            "roborev down": (FakeProbes(roborev_error="connection refused"), "fail"),
        }
        for label, (probes, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.statuses(self.preflight(probes=probes))["review"], expected)

    def test_roborev_probe_reads_the_daemon_api_and_never_runs_the_cli(self):
        preflight = self.gates.preflight
        pages = [{"jobs": [{"id": 1, "worktree_path": str(self.repo)}, {"id": 2, "worktree_path": "/elsewhere"}],
                  "has_more": True, "next_cursor": "c1"},
                 {"jobs": [{"id": 3}], "has_more": False}]
        queries = []

        def fake_get(service, path, headers=None):
            queries.append((service, path))
            return pages[len(queries) - 1]

        with unittest.mock.patch.object(handoff, "handoff_get", fake_get), \
                unittest.mock.patch.object(preflight.subprocess, "run") as run:
            jobs = preflight.Probes().roborev_jobs(self.repo, "feature/x")
        self.assertEqual([job["id"] for job in jobs], [1, 3])
        self.assertTrue(all(service == "roborev" for service, _ in queries))
        self.assertIn("cursor=c1", queries[1][1])
        run.assert_not_called()

    def test_review_reports_budget_and_loop_flag_from_git_dir(self):
        git_dir = Path(run_git(self.repo, "rev-parse", "--absolute-git-dir"))
        (git_dir / "forge-roborev-budget.json").write_text(
            json.dumps({"feature/x": {"branchReviews": 1, "escalation": "loop"}}), encoding="utf-8")
        item = next(i for i in self.preflight()["checks"] if i["name"] == "review")
        self.assertIn("review loop flagged", item["detail"])

    def test_kata_task_health_and_evidence_for_flagged_tasks(self):
        task = {"issue": {"status": "open", "owner": "me", "metadata": {"jira.key": "ABC-1"}}, "labels": []}
        report = self.preflight(probes=FakeProbes([self.job()], task=task), kata_ref="proj#abcd")
        statuses = self.statuses(report)
        self.assertEqual(statuses["kata-task"], "pass")
        self.assertEqual(statuses["kata-health"], "pass")
        self.assertEqual(statuses["change-evidence"], "warn")
        self.assertTrue(report["ready"])

    def test_unflagged_task_and_docs_only_changes_need_no_evidence(self):
        task = {"issue": {"status": "open", "owner": "me", "metadata": {}}, "labels": []}
        report = self.preflight(probes=FakeProbes([self.job()], task=task), kata_ref="proj#abcd")
        self.assertEqual(self.statuses(report)["change-evidence"], "pass")

    def test_kata_failures(self):
        down = FakeProbes([self.job()], health=({"name": "kata-daemon", "ok": False, "detail": "unreachable",
                                                  "action": "restart kata"}, None))
        report = self.preflight(probes=down)
        self.assertFalse(report["ready"])
        missing = self.preflight(probes=FakeProbes([self.job()]), kata_ref="proj#nope")
        self.assertEqual(self.statuses(missing)["kata-task"], "fail")
        closed = {"issue": {"status": "closed", "owner": "me", "metadata": {}}, "labels": []}
        self.assertEqual(self.statuses(self.preflight(probes=FakeProbes([self.job()], task=closed),
                                                      kata_ref="proj#x"))["kata-task"], "warn")

    def test_forge_workspace_targets_are_summarized(self):
        forge = {
            "/workspaces/abc123": {"worktree_path": str(self.repo), "git_head_ref": "feature/x"},
            "/workspaces/abc123/targets": {"targets": [{"type": "kata"}, {"type": "pr"}]},
        }
        task = {"issue": {"status": "open", "owner": "me", "metadata": {}}, "labels": []}
        report = self.preflight(probes=FakeProbes([self.job()], task=task, forge=forge),
                                workspace="abc123", kata_ref="proj#abcd")
        item = next(i for i in report["checks"] if i["name"] == "forge-workspace")
        self.assertEqual(item["status"], "pass")
        self.assertIn("1 Kata target(s), 1 PR target(s)", item["detail"])

    def test_forge_workspace_is_detected_from_override_and_missing_kata_target_warns(self):
        (self.repo / "AGENTS.override.md").write_text("- Workspace ID: abc123\n", encoding="utf-8")
        run_git(self.repo, "add", "-f", "AGENTS.override.md")
        run_git(self.repo, "commit", "-q", "-m", "Override")
        forge = {
            "/workspaces/abc123": {"worktree_path": str(self.repo), "git_head_ref": "feature/x"},
            "/workspaces/abc123/targets": {"targets": []},
        }
        task = {"issue": {"status": "open", "owner": "me", "metadata": {}}, "labels": []}
        head = run_git(self.repo, "rev-parse", "HEAD")
        report = self.preflight(probes=FakeProbes([self.job(git_ref=head[:12])], task=task, forge=forge),
                                kata_ref="proj#abcd")
        self.assertEqual(self.statuses(report)["forge-workspace"], "warn")
        self.assertTrue(report["ready"])

    def test_explicit_workspace_that_cannot_be_read_blocks(self):
        report = self.preflight(workspace="deadbeef")
        self.assertEqual(self.statuses(report)["forge-workspace"], "fail")
        self.assertFalse(report["ready"])

    def test_not_a_repository_is_a_blocked_report(self):
        with tempfile.TemporaryDirectory() as empty, unittest.mock.patch.dict(
                "os.environ", {"GIT_CEILING_DIRECTORIES": str(Path(empty).parent)}):
            report = self.gates.run_preflight(empty, probes=FakeProbes(), environ={})
        self.assertFalse(report["ready"])
        self.assertEqual(report["checks"][0]["name"], "git-repo")

    def test_cli_json_and_exit_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.object(
                self.gates, "run_preflight", return_value={"ready": True, "checks": [], "next_steps": []}):
            self.assertEqual(self.gates.main(["preflight", "--repo", str(self.repo), "--json"]), 0)
        self.assertTrue(json.loads(out.getvalue())["ready"])
        out = io.StringIO()
        blocked = {"ready": False, "checks": [{"name": "x", "status": "fail", "detail": "d", "next_step": "do it"}],
                   "next_steps": ["do it"]}
        with contextlib.redirect_stdout(out), unittest.mock.patch.object(
                self.gates, "run_preflight", return_value=blocked):
            self.assertEqual(self.gates.main(["preflight", "--repo", str(self.repo)]), 1)
        self.assertIn("FAIL x: d", out.getvalue())
        self.assertIn("fix: do it", out.getvalue())
        self.assertIn("BLOCKED", out.getvalue())


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Behavioral tests for prompt, temporary-plan, review, and publication gates (mpew)."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
import unittest.mock


HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE / "workflow-gates.py"


def load_module():
    if not MODULE_PATH.is_file():
        raise FileNotFoundError(f"Missing implementation module: {MODULE_PATH}")
    spec = importlib.util.spec_from_file_location("workflow_gates", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


class NodeExecutableTests(unittest.TestCase):
    def test_uses_the_node_that_engineer_installed_for_the_user(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as home:
            node = Path(home) / ".local/engineer/node/bin/node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\n")
            with unittest.mock.patch.dict("os.environ", {"HOME": home}):
                self.assertEqual(gates._node_executable(), str(node))

    def test_falls_back_to_node_on_path_without_an_installed_node(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as home, unittest.mock.patch.dict("os.environ", {"HOME": home}):
            self.assertEqual(gates._node_executable(), "node")


class PromptSurfaceTests(unittest.TestCase):
    def test_private_pi_surface_loads_repo_policy_without_forge_override(self):
        gates = load_module()
        result = gates.evaluate_prompt_surface("private_pi")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["surface"], "private_pi")
        self.assertFalse(result["forge_workspace_section_injected"])
        self.assertFalse(result["skill_overrides_active"])
        self.assertTrue(result["requires_owner_approval_for_push"])
        self.assertTrue(result["requires_human_merge"])

    def test_forge_workspace_surface_filters_ancestor_agents_and_injects_overrides(self):
        gates = load_module()
        result = gates.evaluate_prompt_surface("forge_workspace")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["surface"], "forge_workspace")
        self.assertTrue(result["forge_workspace_section_injected"])
        self.assertTrue(result["ancestor_agents_filtered"])
        self.assertTrue(result["override_replaces_worktree_agents"])
        self.assertTrue(result["skill_overrides_active"])
        self.assertFalse(result["requires_owner_approval_for_push"])
        self.assertTrue(result["requires_human_merge"])

    def test_roborev_review_surface_enforces_no_mcp_no_skills_readonly_and_opposite_family(self):
        gates = load_module()
        result = gates.evaluate_prompt_surface(
            "roborev_review",
            coding_model="claude-opus-5.5",
            review_model="gemini-4-argon",
        )
        self.assertTrue(result["allowed"])
        self.assertIn("--no-mcp", result["required_flags"])
        self.assertIn("--no-skills", result["required_flags"])
        self.assertEqual(result["coding_family"], "claude")
        self.assertEqual(result["review_family"], "gemini")
        self.assertTrue(result["read_only"])
        self.assertFalse(result["forge_workspace_section_injected"])

        same_family = gates.evaluate_prompt_surface(
            "roborev_review",
            coding_model="claude-opus-5.5",
            review_model="claude-sonnet-5.5",
        )
        self.assertFalse(same_family["allowed"])
        self.assertIn("distinct", same_family["reason"])

    def test_roborev_review_surface_fails_closed_on_empty_model_names(self):
        gates = load_module()
        for coding, review in (("", "gemini-4-argon"), ("claude-opus-5.5", ""), ("", "")):
            with self.subTest(coding=coding, review=review):
                result = gates.evaluate_prompt_surface("roborev_review", coding_model=coding, review_model=review)
                self.assertFalse(result["allowed"])

    def test_roborev_review_surface_defaults_only_unnamed_models(self):
        gates = load_module()
        self.assertTrue(gates.evaluate_prompt_surface("roborev_review")["allowed"])

    def test_prompt_probe_stubs_fetch_and_never_calls_live_forge(self):
        gates = load_module()
        result = gates.evaluate_prompt_surface("forge_workspace")
        self.assertTrue(result["allowed"])
        self.assertTrue(result["fetch_isolated"])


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
        self.assertIn("owner approval", push_blocked["reason"])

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


class RuntimePublicationGuardTests(unittest.TestCase):
    def test_extension_blocks_agent_pr_merge_unless_human_confirms(self):
        gates = load_module()
        cases = gates.probe_publication_guard()
        for name in (
            "agent_pr_merge",
            "chained_gh_merge",
            "human_declined_merge",
            "nested_shell_merge",
            "wrapped_merge",
            "repo_flag_before_merge",
            "api_merge",
        ):
            self.assertTrue(cases[name]["blocked"], name)
        for name in gates.RUNTIME_GUARD_ALLOWED:
            self.assertFalse(cases[name]["blocked"], name)
        self.assertIn("human", cases["agent_pr_merge"]["reason"])
        self.assertTrue(cases["human_confirmed_merge"]["confirm_asked"])
        self.assertFalse(cases["agent_pr_merge"]["confirm_asked"])


class SyntheticTaskDemoTests(unittest.TestCase):
    def test_run_synthetic_demo_executes_red_green_refactor_review_and_publication_gates(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            private_dir = Path(tmp) / "private"
            private_dir.mkdir(mode=0o700)
            receipt_path = private_dir / "receipt.json"

            report = gates.run_synthetic_demo(receipt_path=receipt_path)
            self.assertEqual(report["schema"], "engineer.synthetic-gate-demo/v1")
            self.assertTrue(report["passed"])

            stages = report["stages"]
            self.assertTrue(stages["prompt_gates"]["passed"])
            self.assertFalse(stages["red"]["tests_passed"])
            self.assertNotEqual(stages["red"]["exit_code"], 0)
            self.assertTrue(stages["green"]["tests_passed"])
            self.assertTrue(stages["refactor"]["tests_passed"])
            self.assertNotEqual(stages["green"]["commit"], stages["refactor"]["commit"])

            review_stage = stages["review_gates"]
            self.assertFalse(review_stage["amend_reviewed_commit_allowed"])
            self.assertFalse(review_stage["unresolved_push_allowed"])
            self.assertTrue(review_stage["additive_fix_push_allowed"])
            self.assertNotEqual(review_stage["fix_commit"], stages["refactor"]["commit"])

            plan_stage = stages["plan_gates"]
            self.assertFalse(plan_stage["before_cleanup_allowed"])
            self.assertTrue(plan_stage["after_cleanup_allowed"])
            self.assertTrue(plan_stage["durable_docs_preserved"])

            pub_stage = stages["publication_gates"]
            self.assertFalse(pub_stage["private_pi_unapproved_push_allowed"])
            self.assertTrue(pub_stage["forge_branch_push_allowed"])
            self.assertTrue(pub_stage["forge_pr_create_allowed"])
            self.assertFalse(pub_stage["agent_merge_allowed"])
            self.assertTrue(pub_stage["human_merge_allowed"])
            self.assertTrue(pub_stage["runtime_guard"]["passed"])
            self.assertIn("NotImplementedError", stages["red"]["error_excerpt"])
            self.assertTrue(stages["prompt_gates"]["roborev_review"]["launcher_isolated"])

            self.assertTrue(receipt_path.is_file())
            mode = stat.S_IMODE(receipt_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
            saved = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema"], "engineer.synthetic-gate-demo/v1")

    def test_cli_demo_and_rejects_non_private_receipt_parent(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            open_dir = Path(tmp) / "open"
            open_dir.mkdir(mode=0o755)
            open_dir.chmod(0o755)
            bad_receipt = open_dir / "receipt.json"

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = gates.main(["demo", "--receipt", str(bad_receipt)])
            self.assertEqual(code, 1)
            self.assertIn("private", err.getvalue().lower())

    def test_existing_0644_receipt_is_tightened_to_0600_and_cli_check_publication_supports_state(self):
        gates = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            private_dir = Path(tmp) / "private"
            private_dir.mkdir(mode=0o700)
            receipt_path = private_dir / "receipt.json"
            receipt_path.write_text("{}", encoding="utf-8")
            receipt_path.chmod(0o644)

            gates.run_synthetic_demo(receipt_path=receipt_path)
            self.assertEqual(stat.S_IMODE(receipt_path.stat().st_mode), 0o600)

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = gates.main([
                    "check-publication",
                    "--action",
                    "amend",
                    "--surface",
                    "forge_workspace",
                    "--commit-sha",
                    "abc1234",
                    "--reviewed-commit",
                    "abc1234",
                ])
            self.assertEqual(code, 2)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["allowed"])

            out2, err2 = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                code2 = gates.main([
                    "check-publication",
                    "--action",
                    "push_branch",
                    "--surface",
                    "forge_workspace",
                    "--findings-json",
                    json.dumps([{"id": "F1", "in_scope": True, "confirmed": True, "disposition": "open"}]),
                ])
            self.assertEqual(code2, 2)
            payload2 = json.loads(out2.getvalue())
            self.assertFalse(payload2["allowed"])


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
        preflight = self.gates._load_preflight()
        pages = [{"jobs": [{"id": 1, "worktree_path": str(self.repo)}, {"id": 2, "worktree_path": "/elsewhere"}],
                  "has_more": True, "next_cursor": "c1"},
                 {"jobs": [{"id": 3}], "has_more": False}]
        queries = []

        def fake_get(service, path, headers=None):
            queries.append((service, path))
            return pages[len(queries) - 1]

        local_env = unittest.mock.Mock(handoff_get=fake_get)
        with unittest.mock.patch.object(preflight, "_load", return_value=local_env), \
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
        self.assertIn("restart kata", report["next_steps"])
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

    def test_agent_policy_surfaces_name_the_preflight_command(self):
        root = HERE.parent
        for path in ("scripts/pi-coder-contract.md", "scripts/pi-extensions/forge-workspace/prompts.ts",
                     "context/tools.md", "docs/advanced.md"):
            with self.subTest(path=path):
                self.assertIn("workflow-gates.py preflight", (root / path).read_text(encoding="utf-8"))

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

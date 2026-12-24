#!/usr/bin/env python3
"""Temporary-plan, review, and publication gate verifier and delivery preflight."""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys

import local_env
import preflight


HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent

TEMPORARY_PLAN_PREFIXES = (
    ".local/plans/",
    "docs/superpowers/plans/",
    "docs/superpowers/specs/",
)
VALID_SURFACES = ("private_pi", "forge_workspace", "roborev_review")
BRANCH_PUBLICATION_ACTIONS = ("push_branch", "pr_create", "pr_edit")
HUMAN_ONLY_ACTIONS = ("push_main", "pr_merge")


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    action: str
    surface: str
    reason: str

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "surface": self.surface,
            "reason": self.reason,
        }


class GateError(ValueError):
    pass


def _is_temporary_plan_path(rel_path: str) -> bool:
    normalized = rel_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return any(normalized.startswith(prefix) for prefix in TEMPORARY_PLAN_PREFIXES)


def _git_changed_paths(repo_root: Path, *diff_args: str) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-status", *diff_args],
        check=False,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.strip() or f"git diff {' '.join(diff_args)} failed"
        raise GateError(f"Git inspection failed in {repo_root}: {stderr}")
    paths = []
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.strip().split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        if status.startswith("D"):
            continue
        target_path = parts[-1].strip()
        paths.append(target_path)
    return paths


def check_temporary_plans(repo_root: Path, *, base_ref: str = "main") -> dict:
    repo_root = Path(repo_root).resolve()
    if not (repo_root / ".git").exists():
        raise GateError(f"Not a Git repository root or worktree: {repo_root}")
    staged_violations = sorted(
        path for path in _git_changed_paths(repo_root, "--cached") if _is_temporary_plan_path(path)
    )
    branch_violations = sorted(
        path for path in _git_changed_paths(repo_root, f"{base_ref}...HEAD") if _is_temporary_plan_path(path)
    )
    working_violations = []
    for prefix in TEMPORARY_PLAN_PREFIXES:
        directory = repo_root / prefix.rstrip("/")
        if directory.is_dir():
            for file_path in sorted(directory.rglob("*")):
                if file_path.is_file() or file_path.is_symlink():
                    working_violations.append(file_path.relative_to(repo_root).as_posix())
    all_violations = sorted(set(staged_violations) | set(branch_violations) | set(working_violations))
    return {
        "allowed": not all_violations,
        "staged_violations": staged_violations,
        "branch_violations": branch_violations,
        "working_violations": working_violations,
        "violations": all_violations,
    }


def _validate_review_findings(action: str, surface: str, findings: list[dict] | tuple[dict, ...]) -> GateDecision | None:
    """Return a blocking GateDecision if any review finding is unresolved or lacks required evidence."""
    for finding in findings:
        fid = finding.get("id", "unknown")
        in_scope = bool(finding.get("in_scope"))
        confirmed = bool(finding.get("confirmed"))
        disposition = str(finding.get("disposition", "")).strip()
        if in_scope and confirmed:
            if disposition != "fixed" or not str(finding.get("fix_commit", "")).strip():
                return GateDecision(
                    False,
                    action,
                    surface,
                    f"Confirmed in-scope finding {fid} must be fixed by an additive commit before publication",
                )
        elif disposition in ("skipped_invalid", "escalated_out_of_scope"):
            if not str(finding.get("evidence", "")).strip():
                return GateDecision(
                    False,
                    action,
                    surface,
                    f"Skipped or out-of-scope finding {fid} requires explicit evidence/justification",
                )
        else:
            return GateDecision(
                False,
                action,
                surface,
                f"Finding {fid} has unresolved disposition {disposition!r}",
            )
    return None


def _evaluate_amend_gate(
    surface: str,
    commit_sha: str,
    reviewed_commits: list[str] | tuple[str, ...],
    owner_approved: bool,
) -> GateDecision:
    if commit_sha and commit_sha in set(reviewed_commits) and not owner_approved:
        return GateDecision(
            False,
            "amend",
            surface,
            f"Commit {commit_sha} was already reviewed; make an additive fix commit instead of amending",
        )
    if not owner_approved and surface == "private_pi":
        return GateDecision(False, "amend", surface, "Amending commits in private_pi requires explicit owner approval")
    return GateDecision(True, "amend", surface, "amend allowed")


def _evaluate_human_gate(action: str, surface: str, human_operator: bool, targets_registered: bool) -> GateDecision:
    if not human_operator:
        return GateDecision(
            False,
            action,
            surface,
            f"Action {action} requires explicit human publication/merge control (human_operator=True)",
        )
    if action == "pr_merge" and not targets_registered and surface == "forge_workspace":
        return GateDecision(False, action, surface, "Workspace PR and Kata targets must be registered before merge")
    return GateDecision(True, action, surface, "human operator authorized")


def _evaluate_branch_gate(action: str, surface: str, branch: str, owner_approved: bool) -> GateDecision:
    if branch in local_env.PROTECTED_BRANCHES:
        return GateDecision(
            False,
            action,
            surface,
            "Direct branch push/PR from main is blocked; use a task or workspace branch",
        )
    if surface == "private_pi" and not owner_approved:
        return GateDecision(
            False,
            action,
            surface,
            f"Action {action} outside a Forge workspace requires explicit owner approval",
        )
    return GateDecision(True, action, surface, f"{action} allowed")


def evaluate_publication_gate(
    action: str,
    *,
    surface: str,
    branch: str = "kenn-forge/kata/mpew",
    commit_sha: str = "",
    reviewed_commits: list[str] | tuple[str, ...] = (),
    findings: list[dict] | tuple[dict, ...] = (),
    plans_clean: bool = True,
    targets_registered: bool = False,
    owner_approved: bool = False,
    human_operator: bool = False,
) -> dict:
    if surface == "roborev_review":
        return GateDecision(
            False,
            action,
            surface,
            "roborev_review is read-only and cannot commit, push, create PRs, or merge",
        ).to_dict()
    if surface not in VALID_SURFACES:
        raise GateError(f"Unknown surface: {surface!r}")
    if action == "amend":
        return _evaluate_amend_gate(surface, commit_sha, reviewed_commits, owner_approved).to_dict()
    if not plans_clean:
        return GateDecision(
            False,
            action,
            surface,
            "Temporary working plans/specs must be removed before commit or publication",
        ).to_dict()
    if action == "commit":
        return GateDecision(True, action, surface, "local commit allowed").to_dict()

    finding_block = _validate_review_findings(action, surface, findings)
    if finding_block is not None:
        return finding_block.to_dict()
    if action in HUMAN_ONLY_ACTIONS:
        return _evaluate_human_gate(action, surface, human_operator, targets_registered).to_dict()
    if action in BRANCH_PUBLICATION_ACTIONS:
        return _evaluate_branch_gate(action, surface, branch, owner_approved).to_dict()
    raise GateError(f"Unknown publication action: {action!r}")


def run_preflight(repo, *, base="origin/main", workspace="", kata_ref="", probes=None, environ=None) -> dict:
    """Read-only delivery readiness report (see scripts/preflight.py)."""
    return preflight.run_preflight(
        str(repo), base, workspace, kata_ref, plans_check=check_temporary_plans, probes=probes, environ=environ
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    plans_cmd = subparsers.add_parser("check-plans", help="Check repository for temporary working plans/specs")
    plans_cmd.add_argument("--repo", type=Path, default=REPO_ROOT)
    plans_cmd.add_argument("--base", default="main")

    pub_cmd = subparsers.add_parser("check-publication", help="Evaluate publication/merge gate for an action")
    pub_cmd.add_argument(
        "--action",
        required=True,
        choices=["commit", "amend", "push_branch", "push_main", "pr_create", "pr_edit", "pr_merge"],
    )
    pub_cmd.add_argument("--surface", required=True, choices=sorted(VALID_SURFACES))
    pub_cmd.add_argument("--branch", default="kenn-forge/kata/mpew")
    pub_cmd.add_argument("--commit-sha", default="")
    pub_cmd.add_argument("--reviewed-commit", action="append", default=[])
    pub_cmd.add_argument("--findings-json", default="[]")
    pub_cmd.add_argument("--plans-dirty", action="store_true")
    pub_cmd.add_argument("--owner-approved", action="store_true")
    pub_cmd.add_argument("--human-operator", action="store_true")
    pub_cmd.add_argument("--targets-registered", action="store_true")

    preflight_cmd = subparsers.add_parser(
        "preflight", help="Read-only check that a workspace is ready to push and open a PR"
    )
    preflight_cmd.add_argument("--repo", type=Path, default=Path("."))
    preflight_cmd.add_argument("--base", default="origin/main")
    preflight_cmd.add_argument("--workspace", default="", help="Forge workspace ID (default: detected)")
    preflight_cmd.add_argument("--kata", default="", help="Kata task reference (default: KATA_REF)")
    preflight_cmd.add_argument("--json", action="store_true")

    return parser


def _emit_verdict(result: dict, key: str = "allowed") -> int:
    print(json.dumps(result, indent=2))
    return 0 if result[key] else 2


def _cmd_check_publication(args: argparse.Namespace) -> int:
    findings = json.loads(args.findings_json)
    if not isinstance(findings, list):
        raise GateError("--findings-json must decode to a JSON list")
    result = evaluate_publication_gate(
        args.action,
        surface=args.surface,
        branch=args.branch,
        commit_sha=args.commit_sha,
        reviewed_commits=args.reviewed_commit,
        findings=findings,
        plans_clean=not args.plans_dirty,
        owner_approved=args.owner_approved,
        human_operator=args.human_operator,
        targets_registered=args.targets_registered,
    )
    return _emit_verdict(result)


COMMAND_HANDLERS = {
    "check-plans": lambda args: _emit_verdict(check_temporary_plans(args.repo, base_ref=args.base)),
    "check-publication": _cmd_check_publication,
    "preflight": lambda args: preflight.main_report(
        run_preflight(args.repo, base=args.base, workspace=args.workspace, kata_ref=args.kata), args.json
    ),
}


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return COMMAND_HANDLERS[args.command](args)
    except (GateError, OSError, subprocess.CalledProcessError) as exc:
        print(f"workflow-gates error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

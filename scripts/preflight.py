"""Read-only delivery preflight: one report on whether a workspace is ready to push and open a PR.

Combines the checks agents otherwise run by hand (git state, temporary plans,
change classification and PR evidence, shared-doc conflict guard, roborev coverage, Kata and Forge
linkage). Nothing is enqueued, claimed, registered or written, and no model is
called. Reached through `scripts/workflow-gates.py preflight` and
`./engineer preflight`.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.parse

import local_env
import shared_docs
from script_loader import load_script

HERE = Path(__file__).resolve().parent
SCHEMA = "engineer.preflight/v1"
PROTECTED_BRANCHES = ("main", "master")
BASE_FALLBACKS = ("origin/main", "main")
BUDGET_FILE = "forge-roborev-budget.json"
COMMAND_TIMEOUT = 30
STATUS_ORDER = {"fail": 0, "warn": 1, "pass": 2, "skip": 3}


def _run(argv, cwd, timeout=COMMAND_TIMEOUT):
    """(returncode, stdout, stderr); a missing program or timeout is returncode 127."""
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        return 127, "", str(error)
    return proc.returncode, proc.stdout, proc.stderr


def _git(repo, *args):
    return _run(["git", "-C", str(repo), *args], None)


def check(name, status, detail, next_step=""):
    item = {"name": name, "status": status, "detail": detail}
    if next_step:
        item["next_step"] = next_step
    return item


class Probes:
    """Every read that leaves the repository; tests replace these methods."""

    def roborev_jobs(self, repo, branch):
        """Finished and pending review jobs of this worktree and branch.

        Reads the running daemon's jobs API directly: the roborev CLI starts or
        restarts a daemon when none answers, which a read-only check must not do.
        """
        query = {"branch": branch, "limit": 200}
        jobs = []
        while True:
            page = local_env.handoff_get("roborev", f"/jobs?{urllib.parse.urlencode(query)}")
            jobs += [job for job in page.get("jobs") or []
                     if Path(job.get("worktree_path") or repo).resolve() == Path(repo).resolve()]
            if not page.get("has_more") or not page.get("next_cursor"):
                return jobs
            query["cursor"] = page["next_cursor"]

    def kata_show(self, ref, repo):
        code, out, err = _run(["kata", "show", ref, "--json"], repo)
        if code != 0:
            raise RuntimeError((err or out).strip().splitlines()[-1] if (err or out).strip()
                               else f"kata exited {code}")
        return json.loads(out)

    def kata_health(self, repo):
        """(daemon result, project result) from tool-health.py, without the Librarian index."""
        health = load_script("tool-health.py")
        server, _ = health.environment_defaults()
        server = server.rstrip("/")
        daemon = health.check_daemon(server)
        if not daemon["ok"]:
            return daemon, None
        return daemon, health.check_project(server, Path(repo), None)

    def forge_get(self, path):
        return local_env.handoff_get("forge", path)


def resolve_base(repo, requested):
    """(ref, note): the requested base when it resolves, else origin/main, else main."""
    for ref in dict.fromkeys([requested, *BASE_FALLBACKS]):
        if ref and _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")[0] == 0:
            return ref, ("" if ref == requested else f"base {requested!r} not found; using {ref!r}")
    return None, f"base {requested!r} not found and no origin/main or main to fall back to"


def check_branch(branch, base):
    if not branch:
        return check("git-branch", "fail", "detached HEAD", "Create a feature branch: git switch -c <branch>")
    protected = set(PROTECTED_BRANCHES) | ({base.split("/")[-1]} if base else set())
    if branch in protected:
        return check("git-branch", "fail", f"on protected branch {branch}",
                     "Deliver from a feature branch and PR, never from main: git switch -c <branch>")
    return check("git-branch", "pass", branch)


def check_worktree(repo):
    code, out, err = _git(repo, "status", "--porcelain")
    if code != 0:
        return check("git-worktree", "fail", f"git status failed: {err.strip()}")
    lines = out.splitlines()
    if lines:
        return check("git-worktree", "fail", f"{len(lines)} uncommitted or untracked path(s)",
                     "Commit or discard local changes before delivery (git status shows them).")
    return check("git-worktree", "pass", "clean")


def check_sync(repo, base, note):
    if base is None:
        return check("git-base", "warn", note, "Fetch the base branch: git fetch origin main")
    code, out, err = _git(repo, "rev-list", "--left-right", "--count", f"{base}...HEAD")
    if code != 0:
        return check("git-base", "fail", f"cannot compare with {base}: {err.strip()}")
    behind, ahead = (int(part) for part in out.split())
    detail = f"{ahead} ahead, {behind} behind {base}" + (f" ({note})" if note else "")
    if ahead == 0:
        return check("git-base", "fail", detail, "Nothing to deliver: commit work on the feature branch first.")
    if behind or note:
        step = f"Update the branch with {base} (git rebase or merge) and rerun the tests." if behind else \
            "Fetch the base branch: git fetch origin main"
        return check("git-base", "warn", detail, step)
    return check("git-base", "pass", detail)


def check_upstream(repo, branch):
    code, out, _ = _git(repo, "rev-list", "--count", "@{upstream}..HEAD")
    if code != 0:
        return check("git-push", "pass", f"{branch} has no upstream yet; git push -u origin HEAD publishes it")
    unpushed = int(out.strip() or 0)
    return check("git-push", "pass", f"{unpushed} commit(s) not yet pushed" if unpushed else "up to date with upstream")


def check_pre_push_hook(repo):
    code, out, _ = _git(repo, "config", "--get", "core.hooksPath")
    if code == 0 and out.strip():
        hooks = Path(out.strip()).expanduser()
        if not hooks.is_absolute():
            hooks = Path(_git(repo, "rev-parse", "--show-toplevel")[1].strip()) / hooks
    else:
        hooks = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")[1].strip())
    hook = hooks / "pre-push"
    if hook.is_file() and os.access(hook, os.X_OK):
        return check("pre-push-hook", "pass", str(hook))
    return check("pre-push-hook", "warn", "no executable pre-push hook",
                 "Install the guards: python3 scripts/local_env.py init-repo PATH (or ./engineer add-repo PATH).")


def check_shared_docs(repo, base, in_workspace):
    status, detail, step = shared_docs.check_shared_docs(_git, repo, base, in_workspace)
    return check("shared-docs", status, detail, step)


def check_rebase_needed(repo, base):
    status, detail, step = shared_docs.check_rebase_needed(_git, repo, base)
    return check("rebase-needed", status, detail, step)


def check_plans(repo, base, plans_check):
    try:
        result = plans_check(repo, base_ref=base or "HEAD")
    except Exception as error:  # GateError from the caller's implementation
        return check("temporary-plans", "fail", str(error))
    if result["allowed"]:
        return check("temporary-plans", "pass", "no temporary plans or specs")
    return check("temporary-plans", "fail", "temporary plans present: " + ", ".join(result["violations"]),
                 "Move shipped usage into a new doc file named for the capability (or the few lines of README.md or context/ it makes wrong), then remove the plan files and commit the removal.")


def kata_wants_evidence(task):
    if not task:
        return False
    issue = task.get("issue") or {}
    labelled = any(item.get("label") == "evidence" for item in task.get("labels") or [])
    return bool((issue.get("metadata") or {}).get("jira.key")) or labelled


def check_evidence(repo, base, task, ref):
    if base is None:
        return check("change-evidence", "skip", "no base to classify against")
    try:
        report = load_script("demo-capture.py").classify(repo, base)
    except Exception as error:  # CaptureError and git failures
        return check("change-evidence", "warn", f"cannot classify the diff: {error}")
    groups = ", ".join(f"{name} {len(paths)}" for name, paths in report["changes"].items() if paths) or "no changes"
    needed = report["evidence"]
    if not ref:
        return check("change-evidence", "pass", f"{groups}; no Kata task, so evidence is not enforced")
    if not needed:
        return check("change-evidence", "pass", f"{groups}; no PR evidence needed")
    if not kata_wants_evidence(task):
        return check("change-evidence", "pass", f"{groups}; task has no jira.key or evidence label, "
                     f"so {', '.join(needed)} is optional")
    script = HERE / "demo-capture.py"
    return check("change-evidence", "warn", f"{groups}; PR needs {', '.join(needed)}",
                 f"After gh pr create, capture and publish it: python3 {script} classify, then "
                 "capture --walkthrough / evidence and publish (context/demo-capture.md).")


# Job types that review a commit or range; fix, task, insights and classifier
# jobs produce no review of the branch.
REVIEW_JOB_TYPES = ("review", "range")


def covering_jobs(jobs, head):
    reviews = [job for job in jobs if job.get("job_type") in REVIEW_JOB_TYPES]
    done = [job for job in reviews if job.get("status") == "done"]

    def ends_at_head(job):
        end = str(job.get("git_ref", "")).split("..")[-1]
        return len(end) >= 7 and head.startswith(end) or end == head

    return reviews, [job for job in done if ends_at_head(job)], [
        job for job in reviews if job.get("status") in ("queued", "running") and ends_at_head(job)]


def check_review(repo, branch, head, probes):
    try:
        jobs = probes.roborev_jobs(repo, branch)
    except (RuntimeError, ValueError, OSError) as error:
        return check("review", "fail", f"roborev unavailable: {error}",
                     "Start the roborev service (python3 scripts/local_env.py status) and rerun; "
                     "an unavailable review is not passing evidence.")
    budget = read_budget(repo, branch)
    reviews, covered, pending = covering_jobs(jobs, head)
    note = ""
    if budget.get("escalation"):
        note = "; review loop flagged: stop, summarize open findings and hand off"
    elif budget.get("branchReviews"):
        note = f"; branch review budget used ({budget['branchReviews']})"
    # An unresolved failing review blocks delivery even after HEAD moves past it.
    open_fail = [job for job in reviews
                 if job.get("status") == "done" and job.get("verdict") == "F" and not job.get("closed")]
    if open_fail:
        ids = ", ".join(str(job["id"]) for job in open_fail)
        return check("review", "fail", f"review job {ids} has open findings{note}",
                     f"Confirm each finding, fix task-scoped medium+ ones, then roborev respond {open_fail[0]['id']} "
                     "and close it when resolved.")
    if covered:
        ids = ", ".join(str(job["id"]) for job in covered)
        return check("review", "pass", f"HEAD reviewed by job {ids}{note}")
    if pending:
        return check("review", "warn", f"review job {pending[0]['id']} for HEAD is still {pending[0]['status']}{note}",
                     f"Wait for it: roborev show {pending[0]['id']}")
    if reviews:
        return check("review", "warn", f"{len(reviews)} job(s) on {branch}, none cover HEAD{note}",
                     "Reuse earlier evidence for unchanged code, or run roborev review <sha> on the newest commit.")
    return check("review", "fail", f"no roborev job on {branch}{note}",
                 "Run once per delivery: roborev review --branch --wait --min-severity medium")


def read_budget(repo, branch):
    code, out, _ = _git(repo, "rev-parse", "--absolute-git-dir")
    if code != 0:
        return {}
    try:
        return json.loads((Path(out.strip()) / BUDGET_FILE).read_text()).get(branch) or {}
    except (OSError, ValueError, AttributeError):
        return {}


def check_kata_health(repo, probes):
    try:
        results = [item for item in probes.kata_health(repo) if item]
    except Exception as error:
        return check("kata-health", "fail", f"cannot check Kata: {error}",
                     "Run python3 scripts/tool-health.py --cwd . for the remedy.")
    bad = [item for item in results if not item["ok"]]
    if bad:
        return check("kata-health", "fail", "; ".join(f"{item['name']}: {item['detail']}" for item in bad),
                     bad[0].get("action") or "Run python3 scripts/tool-health.py --cwd . for the remedy.")
    return check("kata-health", "pass", "; ".join(item["detail"] for item in results))


def fetch_task(ref, repo, probes):
    """(task, check) for the Kata reference; both None-safe when no reference is set."""
    if not ref:
        return None, check("kata-task", "skip", "no Kata task (set KATA_REF or pass --kata)")
    try:
        task = probes.kata_show(ref, repo)
    except (RuntimeError, ValueError, OSError) as error:
        return None, check("kata-task", "fail", f"cannot read {ref}: {error}",
                           "Check the reference with kata list, or pass --kata PROJECT#ID.")
    issue = task.get("issue") or {}
    if issue.get("status") != "open":
        return task, check("kata-task", "warn", f"{ref} is {issue.get('status')}",
                           "Confirm this is the right task before delivery.")
    if not issue.get("owner"):
        return task, check("kata-task", "warn", f"{ref} is open but unclaimed", f"Claim it: kata claim {ref}")
    return task, check("kata-task", "pass", f"{ref} open, owner {issue['owner']}")


WORKSPACE_ID_RE = re.compile(r"Workspace ID:\s*([0-9a-f]+)")


def in_forge_workspace(repo, environ):
    """True inside a Forge workspace, whether or not its ID can be read from the override file."""
    return (Path(repo) / "AGENTS.override.md").is_file() or bool(environ.get("KENN_FORGE_RUNTIME_SESSION_KEY"))


def detect_workspace(repo, environ):
    override = Path(repo) / "AGENTS.override.md"
    try:
        match = WORKSPACE_ID_RE.search(override.read_text())
    except OSError:
        match = None
    if match:
        return match.group(1)
    key = environ.get("KENN_FORGE_RUNTIME_SESSION_KEY", "")
    return key.split("_")[0] if "_" in key else ""


def check_forge(repo, branch, workspace, explicit, ref, probes):
    if not workspace:
        return check("forge-workspace", "skip", "no workspace (pass --workspace ID inside Forge)")
    miss = "fail" if explicit else "warn"
    quoted = urllib.parse.quote(workspace)
    try:
        record = probes.forge_get(f"/workspaces/{quoted}")
        targets = probes.forge_get(f"/workspaces/{quoted}/targets").get("targets") or []
    except Exception as error:
        return check("forge-workspace", miss, f"cannot read workspace {workspace}: {error}",
                     "Check the Forge service: python3 scripts/local_env.py status")
    if Path(record.get("worktree_path", "")).resolve() != Path(repo).resolve():
        return check("forge-workspace", miss, f"workspace {workspace} is at {record.get('worktree_path')}",
                     "Run preflight from the workspace worktree, or pass the right --workspace.")
    if record.get("git_head_ref") != branch:
        return check("forge-workspace", miss, f"workspace branch is {record.get('git_head_ref')}, not {branch}",
                     "Switch back to the workspace branch.")
    kata = [item for item in targets if item.get("type") == "kata"]
    prs = [item for item in targets if item.get("type") == "pr"]
    detail = f"workspace {workspace}: {len(kata)} Kata target(s), {len(prs)} PR target(s)"
    if ref and not kata:
        return check("forge-workspace", "warn", detail,
                     "Register the task: mcp__kenn_forge__kenn_forge_add_workspace_kata_target.")
    if not prs:
        detail += " (Forge links the branch PR after gh pr create)"
    return check("forge-workspace", "pass", detail)


def run_preflight(repo=".", base="origin/main", workspace="", kata_ref="", *, plans_check, probes=None,
                  environ=None):
    probes = probes or Probes()
    environ = os.environ if environ is None else environ
    code, out, err = _git(repo, "rev-parse", "--show-toplevel")
    if code != 0:
        checks = [check("git-repo", "fail", f"{repo} is not a Git repository: {err.strip()}",
                        "Run from a workspace worktree or pass --repo PATH.")]
        return finish({"repo": str(repo), "branch": "", "base": None, "head": ""}, checks)
    top = Path(out.strip())
    branch = _git(top, "branch", "--show-current")[1].strip()
    head = _git(top, "rev-parse", "HEAD")[1].strip()
    base_ref, base_note = resolve_base(top, base)
    ref = kata_ref or environ.get("KATA_REF", "").strip()
    explicit = bool(workspace)
    workspace = workspace or detect_workspace(top, environ)
    task, task_check = fetch_task(ref, top, probes)
    checks = [
        check_branch(branch, base_ref),
        check_worktree(top),
        check_sync(top, base_ref, base_note),
        check_upstream(top, branch),
        check_pre_push_hook(top),
        check_plans(top, base_ref, plans_check),
        check_shared_docs(top, base_ref, explicit or in_forge_workspace(top, environ)),
        check_rebase_needed(top, base_ref),
        check_evidence(top, base_ref, task, ref),
        check_review(top, branch, head, probes),
        check_kata_health(top, probes),
        task_check,
        check_forge(top, branch, workspace, explicit, ref, probes),
    ]
    return finish({"repo": str(top), "branch": branch, "base": base_ref, "head": head}, checks)


def finish(facts, checks):
    ordered = sorted((item for item in checks if item.get("next_step")),
                     key=lambda item: STATUS_ORDER[item["status"]])
    steps = list(dict.fromkeys(item["next_step"] for item in ordered))
    return {"schema": SCHEMA, "ready": not any(item["status"] == "fail" for item in checks),
            **facts, "checks": checks, "next_steps": steps}


def render(report):
    lines = []
    for item in report["checks"]:
        lines.append(f"{item['status'].upper():4} {item['name']}: {item['detail']}")
        if item.get("next_step") and item["status"] in ("fail", "warn"):
            lines.append(f"  fix: {item['next_step']}")
    lines.append("READY to push and open a PR" if report["ready"]
                 else "BLOCKED: resolve the FAIL checks above, then rerun preflight")
    return "\n".join(lines)


def main_report(report, as_json):
    print(json.dumps(report, indent=2) if as_json else render(report))
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    sys.exit("run through scripts/workflow-gates.py preflight")

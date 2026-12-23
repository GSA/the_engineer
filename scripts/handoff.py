"""Read-only verification of a Forge Kata workspace's task, worktree, Pi, AgentsView and roborev linkage."""

import json
from pathlib import Path
import subprocess
import urllib.error
import urllib.parse
import urllib.request

import env_core

HANDOFF_BASES = {"forge": lambda: env_core.loopback(env_core.FORGE_PORT, "/api/v1"),
                 "roborev": lambda: env_core.loopback(env_core.ROBOREV_PORT, "/api"),
                 "agentsview": lambda: env_core.loopback(env_core.AGENTSVIEW_PORT, "/api/v1")}


def handoff_get(service, path, headers=None):
    """Read-only GET against one loopback service; isolated so tests can replace it."""
    request = urllib.request.Request(HANDOFF_BASES[service]() + path,
                                     headers={"Accept": "application/json", **(headers or {})})
    with env_core.HTTP.open(request, timeout=15) as response:
        return json.load(response)


def roborev_jobs(**query):
    """Yield the jobs the running roborev daemon lists for ``query``, following its pages lazily."""
    query = {**query, "limit": 200}
    while True:
        page = handoff_get("roborev", f"/jobs?{urllib.parse.urlencode(query)}")
        yield from page.get("jobs") or []
        if not page.get("has_more") or not page.get("next_cursor"):
            return
        query["cursor"] = page["next_cursor"]


class HandoffChecks:
    """The linkage probes for one workspace; each returns a detail line or raises RuntimeError.

    Probes share what earlier ones learned (the worktree, the Pi session, the review job), so a
    broken link reports once and its dependents report that their prerequisite is missing.
    """

    def __init__(self, workspace_id, commit=None):
        self.workspace_id = workspace_id
        self.commit = commit
        self.workspace = handoff_get("forge", f"/workspaces/{urllib.parse.quote(workspace_id)}")
        self.kata = self.workspace.get("kata") or {}
        self.worktree_path = Path(self.workspace["worktree_path"]).resolve()
        self.session = None
        self.job = None

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.worktree_path), *args], text=True,
                              capture_output=True, check=True, timeout=15).stdout.strip()

    def task_detail(self):
        kata = self.kata
        result = handoff_get("forge", f"/kata/daemons/{kata['daemon_id']}/issues/{kata['issue_uid']}")
        issue = result["detail"]["issue"]
        if result.get("daemon_health") != "connected":
            raise RuntimeError(f"Kata daemon health is {result.get('daemon_health')}")
        if (issue["uid"], issue["title"]) != (kata["issue_uid"], kata["title"]):
            raise RuntimeError("Forge task detail differs from the workspace's Kata task")
        return f"{kata['qualified_id']} {issue['title']!r}"

    def task_mapping(self):
        kata, workspace = self.kata, self.workspace
        expected = f"{workspace['repo_owner']}/{workspace['repo_name']}".lower()
        mappings = handoff_get("forge", "/kata/project-mappings",
                               {"X-Kenn-Forge-Kata-Daemon": kata["daemon_id"]})
        if mappings["daemon_id"] != kata["daemon_id"]:
            raise RuntimeError(f"Forge returned daemon {mappings['daemon_id']} mappings")
        mapping = next((project for project in mappings["projects"]
                        if project["project_uid"] == kata["project_uid"]), None)
        if mapping is None:
            raise RuntimeError(f"Forge has no mapping for Kata project {kata['project_uid']}")
        actual = (mapping.get("repo") or {}).get("repo_path", "").lower()
        if mapping["status"] != "mapped" or actual != expected:
            raise RuntimeError(f"project maps to {actual or mapping['status']}, not {expected}")
        return f"{kata['project_uid']} -> {expected}"

    def worktree(self):
        branch = self.git("branch", "--show-current")
        if branch != self.workspace["git_head_ref"]:
            raise RuntimeError(f"worktree is on {branch!r}, not {self.workspace['git_head_ref']!r}")
        return f"{self.worktree_path} on {branch}"

    def pi_launch(self):
        sessions = handoff_get("forge", f"/workspaces/{urllib.parse.quote(self.workspace_id)}/agent-sessions")
        session = next((item for item in sessions["sessions"] if item["agent"] == "pi"), None)
        if session is None:
            raise RuntimeError("Forge reports no Pi session for this workspace")
        self.session = session["session_id"]
        return f"target {session['target_key']} session {self.session}"

    def agentsview(self):
        if self.session is None:
            raise RuntimeError("no Pi session to look up")
        try:
            session = handoff_get("agentsview", f"/sessions/pi:{self.session}")
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"AgentsView has not indexed pi:{self.session} "
                               f"(HTTP {error.code})") from None
        if Path(session["cwd"]).resolve() != self.worktree_path:
            raise RuntimeError(f"AgentsView session cwd is {session['cwd']}")
        return session["id"]

    def resume(self):
        if self.session is None:
            raise RuntimeError("no Pi session to resume")
        saved = next((env_core.STATE / "pi/sessions").rglob(f"*_{self.session}.jsonl"), None)
        if saved is None:
            raise RuntimeError("no saved Pi session file; Forge cannot resume with --session")
        return f"pi --session {self.session}"

    def review_job(self):
        sha = self.git("rev-parse", self.commit or "HEAD")
        job = next((job for job in roborev_jobs(branch=self.workspace["git_head_ref"], status="done",
                                                exclude_job_type="fix")
                    if env_core.roborev_job_head(job) == sha and job["status"] == "done"
                    and job.get("job_type") != "fix"
                    and Path(job["worktree_path"]).resolve() == self.worktree_path), None)
        if job is None:
            raise RuntimeError(f"no finished roborev job in this worktree ends at {sha[:12]}")
        self.job = job
        return f"job {job['id']} verdict {job.get('verdict')} {job.get('web_url', '')}".rstrip()

    def review_disposition(self):
        job = self.job
        if job is None:
            raise RuntimeError("no review job to dispose")
        if job.get("verdict") == "P":
            return "passed"
        if job.get("closed"):
            return "closed"
        responses = handoff_get("roborev", f"/comments?job_id={job['id']}")["responses"]
        if not responses:
            raise RuntimeError(f"failing job {job['id']} has no comment or close; "
                               f"record a disposition with roborev comment {job['id']}")
        return f"{len(responses)} stored response(s)"

    def checks(self):
        """(name, probe) in report order."""
        return (("task-detail", self.task_detail), ("task-mapping", self.task_mapping),
                ("worktree", self.worktree), ("pi-launch", self.pi_launch),
                ("agentsview", self.agentsview), ("resume", self.resume),
                ("review-job", self.review_job), ("review-disposition", self.review_disposition))


def verify_handoff(workspace_id, commit=None):
    """Check one Forge Kata workspace's task, worktree, Pi, AgentsView and roborev linkage.

    Every probe is a read-only GET or git read; nothing is launched, claimed or closed.
    """
    handoff = HandoffChecks(workspace_id, commit)
    checks = handoff.checks()
    failures = []
    for name, probe in checks:
        try:
            detail = probe()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError,
                subprocess.SubprocessError) as error:
            failures.append(name)
            print(f"FAIL {name}: {error}", flush=True)
        else:
            print(f"PASS {name}: {detail}", flush=True)
    # Forge renders its Reviews tab only for pull_request workspaces; a Kata workspace's
    # review linkage is the roborev post-commit route and standalone review page.
    item_type = handoff.workspace["item_type"]
    if item_type == "pull_request":
        print("PASS native-review-ui: Forge Reviews tab", flush=True)
    else:
        print(f"GAP native-review-ui: Forge shows no Reviews tab for {item_type} "
              "workspaces; use the roborev review page above", flush=True)
    print(f"Handoff: {len(checks) - len(failures)}/{len(checks)} checks passed; read-only, no model call.")
    return failures

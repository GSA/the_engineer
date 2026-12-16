#!/usr/bin/env python3
"""Replay merged PRs through the shared-docs check (the_engineer#a96f before/after eval).

Reads merged PRs from GitHub with `gh` (read-only), applies the same thresholds as
the `shared-docs` preflight check (`scripts/shared_docs.py`, defaults, Forge
workspace on) and prints aggregate counts only: no PR numbers, titles, paths or
authors. "Conflicted during review" has two proxies, because GitHub does not
keep a conflict history:

- `updated_from_base`: a merge commit on the PR branch (the author merged the
  base branch in during review, usually to resolve a conflict).
- `overlapped`: another PR merged into the base branch while this one was open
  and edited the same shared doc (the `rebase-needed` check flags this case when
  the branch is behind). `*_flagged` counts those that `shared-docs` also warns
  or fails on; `updated_from_base_flagged_or_overlapped` counts the updated
  PRs that either check would have raised.

Usage: python3 scripts/eval_shared_docs.py --days 14 REPO [REPO ...]
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import shared_docs


def gh_json(*args):
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or "gh failed")
    return json.loads(proc.stdout or "null")


PR_LIMIT = 500


def fetch_prs(repo, since, limit=None):
    """Merged PRs since `since` as dicts with created, merged, entries and merge_commits.

    `gh pr list` silently truncates at `--limit`; a listing that fills it may be
    incomplete, so raise rather than return undercounted totals.
    """
    limit = PR_LIMIT if limit is None else limit
    listing = gh_json("pr", "list", "--repo", repo, "--state", "merged", "--limit", str(limit),
                      "--search", f"merged:>={since:%Y-%m-%d}", "--json", "number,createdAt,mergedAt")
    if len(listing) >= limit:
        raise RuntimeError(f"incomplete results for {repo}: {len(listing)} merged PRs reaches the {limit} listing cap; "
                           "use a shorter --days window")
    prs = []
    for item in listing:
        number = item["number"]
        files = gh_json("api", "--paginate", "--slurp", f"repos/{repo}/pulls/{number}/files?per_page=100")
        commits = gh_json("api", "--paginate", "--slurp", f"repos/{repo}/pulls/{number}/commits?per_page=100")
        files = [entry for page in files for entry in page]
        commits = [entry for page in commits for entry in page]
        prs.append({
            "created": item["createdAt"], "merged": item["mergedAt"],
            "entries": [(f["filename"], f["additions"], f["deletions"], f["status"] == "added") for f in files],
            "merge_commits": sum(1 for c in commits if len(c.get("parents") or []) > 1),
        })
    return prs


def replay(prs, config=None, since=""):
    """Aggregate counts for PR dicts (see `fetch_prs`).

    Only PRs merged at or after the ISO timestamp `since` are counted; earlier
    PRs are history for the overlap test, so a PR open across the cutoff still
    sees the merges that happened before it.
    """
    config = config or shared_docs.load_config(Path("/nonexistent"))[0]
    levels = []
    touched = []
    for pr in prs:
        found = shared_docs.assess(pr["entries"], config, in_workspace=True)
        levels.append(max((f["level"] for f in found), key=("pass", "warn", "fail").index, default="pass"))
        touched.append({f["path"] for f in found})
    overlapped = []
    for i, pr in enumerate(prs):
        others = [touched[j] for j, other in enumerate(prs)
                  if j != i and pr["created"] < other["merged"] < pr["merged"]]
        overlapped.append(bool(touched[i] and any(touched[i] & paths for paths in others)))
    updated = [pr["merge_commits"] > 0 for pr in prs]
    flagged = [level != "pass" for level in levels]
    cohort = [pr["merged"] >= since for pr in prs]

    def count(mask, condition=None):
        return sum(1 for i, on in enumerate(mask) if on and cohort[i] and (condition is None or condition[i]))

    return {
        "prs": sum(cohort),
        "warn": sum(1 for i, level in enumerate(levels) if cohort[i] and level == "warn"),
        "fail": sum(1 for i, level in enumerate(levels) if cohort[i] and level == "fail"),
        "updated_from_base": count(updated),
        "updated_from_base_flagged": count(updated, flagged),
        "overlapped": count(overlapped),
        "overlapped_flagged": count(overlapped, flagged),
        "updated_from_base_flagged_or_overlapped": count(updated, [a or b for a, b in zip(flagged, overlapped)]),
    }


def merge_totals(results):
    return {key: sum(result[key] for result in results) for key in results[0]} if results else {}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("repos", nargs="+", help="OWNER/NAME")
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args(argv)
    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    results = []
    for repo in args.repos:
        try:
            cohort = fetch_prs(repo, since)
            if not cohort:
                results.append(replay([]))
                continue
            # History back to the earliest PR creation, so overlaps that merged before the cutoff count.
            earliest = datetime.fromisoformat(min(pr["created"] for pr in cohort).replace("Z", "+00:00"))
            results.append(replay(fetch_prs(repo, min(earliest, since)), since=f"{since:%Y-%m-%dT%H:%M:%SZ}"))
        except (RuntimeError, ValueError) as error:
            print(f"eval error: {error}", file=sys.stderr)
            return 1
    print(json.dumps({"days": args.days, "repos": len(results), **merge_totals(results)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

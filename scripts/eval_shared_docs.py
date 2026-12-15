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


def fetch_prs(repo, since):
    """Merged PRs since `since` as dicts with created, merged, files and merge_commits."""
    listing = gh_json("pr", "list", "--repo", repo, "--state", "merged", "--limit", "500",
                      "--search", f"merged:>={since:%Y-%m-%d}", "--json", "number,createdAt,mergedAt")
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


def replay(prs, config=None):
    """Aggregate counts for a list of PR dicts (see `fetch_prs`)."""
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

    def count(mask, condition=None):
        return sum(1 for i, on in enumerate(mask) if on and (condition is None or condition[i]))

    return {
        "prs": len(prs),
        "warn": levels.count("warn"),
        "fail": levels.count("fail"),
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
            results.append(replay(fetch_prs(repo, since)))
        except (RuntimeError, ValueError) as error:
            print(f"eval error: {error}", file=sys.stderr)
            return 1
    print(json.dumps({"days": args.days, "repos": len(results), **merge_totals(results)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

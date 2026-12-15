"""Shared-docs conflict guard for the delivery preflight (the_engineer#a96f).

Parallel Forge workspaces keep editing the same few documents (README.md,
AGENTS.md, `context/` and `docs/` markdown), and those edits are the most
common merge conflicts. This module reads the branch diff against the merge
base and reports large edits to documents that already exist on the base
branch. A new file always passes. Nothing is written and no model is called.

Pure logic (`assess`) is separate from the Git reads so that the replay eval
(`scripts/eval_shared_docs.py`) reuses the same thresholds. `git` is a
callable `(repo, *args) -> (returncode, stdout, stderr)` supplied by
`scripts/preflight.py`. Usage: `context/shared-docs-check.md`.
"""

import fnmatch
import json
from pathlib import Path

CONFIG_FILE = ".shared-docs.json"
DEFAULT_PATTERNS = ("README.md", "AGENTS.md", "context/*.md", "docs/*.md")
MAX_REMOVED = 20
MAX_CHANGED = 60
# Files whose edits fail (not warn) inside a Forge workspace: status lives in Kata and the PR.
WORKSPACE_FORBIDDEN = ("context/status.md",)

STEPS = (
    "Move new material into a new file and link it from the shared doc with one line.",
    "Restore main's text for shared-doc lines you did not need to change "
    "(git diff <base>... -- <file>, then git checkout <base> -- <file> and redo the minimal edit).",
    "Update the branch with origin/main (an additive merge keeps history; rebase only when the owner asks).",
)
STATUS_STEP = ("Do not edit context/status.md in a Forge workspace; record status in Kata and the PR "
               "(git checkout <base> -- context/status.md).")


def load_config(repo):
    """(config, note): defaults overlaid with the optional `.shared-docs.json` at the repo root.

    Keys: `paths` (extra globs added to the defaults), `max_removed`, `max_changed`.
    An unreadable or invalid file falls back to the defaults and says so in `note`.
    """
    config = {"patterns": list(DEFAULT_PATTERNS), "max_removed": MAX_REMOVED, "max_changed": MAX_CHANGED}
    path = Path(repo) / CONFIG_FILE
    if not path.is_file():
        return config, ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        paths = raw.get("paths", [])
        if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
            raise ValueError("paths must be a list of strings")
        for key in ("max_removed", "max_changed"):
            value = raw.get(key, config[key])
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{key} must be a non-negative integer")
            config[key] = value
    except (OSError, ValueError, AttributeError) as error:
        return {"patterns": list(DEFAULT_PATTERNS), "max_removed": MAX_REMOVED, "max_changed": MAX_CHANGED}, \
            f"ignored invalid {CONFIG_FILE}: {error}"
    config["patterns"] = list(dict.fromkeys([*DEFAULT_PATTERNS, *paths]))
    return config, ""


def is_shared(path, patterns):
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def assess(entries, config, in_workspace=False):
    """Findings for edits to pre-existing shared docs.

    `entries` are `(path, added_lines, removed_lines, is_new)`. Returns the shared
    docs that were edited as dicts with `path`, `added`, `removed`, `level`
    (`pass`, `warn` or `fail`) and `reason`. Rewritten lines count as removed
    plus added.
    """
    findings = []
    for path, added, removed, is_new in sorted(entries):
        if is_new or not is_shared(path, config["patterns"]):
            continue
        level, reason = "pass", ""
        if in_workspace and path in WORKSPACE_FORBIDDEN:
            level, reason = "fail", "edited inside a Forge workspace"
        elif removed > config["max_removed"]:
            level, reason = "warn", f"{removed} lines removed (limit {config['max_removed']})"
        elif added + removed > config["max_changed"]:
            level, reason = "warn", f"{added + removed} lines changed (limit {config['max_changed']})"
        findings.append({"path": path, "added": added, "removed": removed, "level": level, "reason": reason})
    return findings


def summarize(findings):
    """(status, detail, next_step) for a list of findings."""
    if not findings:
        return "pass", "no pre-existing shared docs edited", ""
    parts = [f"{item['path']} +{item['added']}/-{item['removed']}"
             + (f" ({item['reason']})" if item["level"] != "pass" else "") for item in findings]
    if any(item["level"] == "fail" for item in findings):
        return "fail", "; ".join(parts), STATUS_STEP + " " + " ".join(STEPS)
    if any(item["level"] == "warn" for item in findings):
        return "warn", "; ".join(parts), " ".join(STEPS)
    return "pass", "; ".join(parts), ""


def _z(output):
    return [part for part in output.split("\0") if part]


def branch_entries(git, repo, merge_base):
    """`(path, added, removed, is_new)` for the branch diff, or None when Git fails."""
    code, out, _ = git(repo, "diff", "--no-renames", "--numstat", "-z", merge_base, "HEAD")
    code2, new, _ = git(repo, "diff", "--no-renames", "--name-only", "-z", "--diff-filter=A", merge_base, "HEAD")
    if code or code2:
        return None
    new_paths = set(_z(new))
    entries = []
    for record in _z(out):
        added, removed, path = record.split("\t", 2)
        entries.append((path, int(added) if added.isdigit() else 0, int(removed) if removed.isdigit() else 0,
                        path in new_paths))
    return entries


def check_shared_docs(git, repo, base, in_workspace):
    """`(status, detail, next_step)` for the `shared-docs` preflight check."""
    if base is None:
        return "skip", "no base to compare against", ""
    code, merge_base, err = git(repo, "merge-base", base, "HEAD")
    if code:
        return "warn", f"no merge base with {base}: {err.strip()}", ""
    entries = branch_entries(git, repo, merge_base.strip())
    if entries is None:
        return "warn", f"cannot diff against {base}", ""
    config, note = load_config(repo)
    status, detail, step = summarize(assess(entries, config, in_workspace))
    if note:
        detail += f"; {note}"
        status = "warn" if status == "pass" else status
        step = step or f"Fix or remove {CONFIG_FILE}."
    return status, detail, step


def check_rebase_needed(git, repo, base):
    """`(status, detail, next_step)`: the branch is behind base and a file it edits changed on base."""
    if base is None:
        return "skip", "no base to compare against", ""
    code, merge_base, _ = git(repo, "merge-base", base, "HEAD")
    code2, base_head, _ = git(repo, "rev-parse", base)
    if code or code2:
        return "skip", f"cannot find the merge base with {base}", ""
    merge_base, base_head = merge_base.strip(), base_head.strip()
    if merge_base == base_head:
        return "pass", f"up to date with {base}", ""
    ours = git(repo, "diff", "--no-renames", "--name-only", "-z", merge_base, "HEAD")
    theirs = git(repo, "diff", "--no-renames", "--name-only", "-z", merge_base, base)
    if ours[0] or theirs[0]:
        return "warn", f"cannot compare changed files with {base}", ""
    both = sorted(set(_z(ours[1])) & set(_z(theirs[1])))
    if not both:
        return "pass", f"behind {base}, but no edited file changed there", ""
    shown = ", ".join(both[:5]) + (f" and {len(both) - 5} more" if len(both) > 5 else "")
    return ("warn", f"behind {base}; {len(both)} edited file(s) also changed there: {shown}",
            f"Update the branch with {base} now and resolve conflicts before review "
            "(additive merge; rebase only when the owner asks).")

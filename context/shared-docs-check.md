# Shared-docs conflict guard

`./engineer preflight` (`python3 scripts/workflow-gates.py preflight`) runs two
checks that stop parallel Forge workspaces from conflicting on shared docs
(`scripts/shared_docs.py`, tests in `scripts/test_shared_docs.py`).

## `shared-docs`

Compares the branch with the merge base of `origin/main` and reports edits to
**pre-existing** shared docs. New files always pass. Shared docs are
`README.md`, `AGENTS.md`, `context/*.md` and `docs/**/*.md`.

- `warn`: a doc loses more than 20 lines, or has more than 60 changed lines
  (added plus removed). A rewritten line counts as one removed and one added.
- `fail`: `context/status.md` is edited inside a Forge workspace. Status belongs
  in Kata and the PR.
- A `warn` does not block delivery. A `fail` does.

Next steps the report gives:

1. Put new material in a new file and link it with one line.
2. Restore main's text for lines you did not need to change.
3. Update the branch with `origin/main` (additive merge; rebase only when the owner asks).

Optional repo config, `.shared-docs.json` at the repo root:

```json
{"paths": ["CHANGELOG.md", "docs/**/*.rst"], "max_removed": 20, "max_changed": 60}
```

`paths` adds globs to the defaults (`*` also matches `/`). A bad file is ignored
with a `warn`.

## `rebase-needed`

`warn` when the branch is behind `origin/main` and a file the branch edits also
changed on `origin/main`. Update the branch before review.

## Replay eval

`python3 scripts/eval_shared_docs.py --days 14 OWNER/NAME [...]` replays merged
PRs (read-only `gh`) through the same thresholds, with every PR treated as run
in a Forge workspace. It prints aggregate counts only. GitHub keeps no conflict
history, so "conflicted during review" is approximated by a merge commit from
the base branch on the PR (`updated_from_base`) and by another PR merging into
the same shared doc while this one was open (`overlapped`). The merged-PR
listing is capped at 500; when either window reaches the cap the eval exits 1
with an "incomplete results" error and no totals, so use a shorter `--days`.

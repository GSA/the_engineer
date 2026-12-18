# Shared-docs conflict guard

`./engineer preflight` (`python3 scripts/workflow-gates.py preflight`) runs two
checks that stop parallel Forge workspaces from conflicting on shared docs
(`scripts/shared_docs.py`, tests in `scripts/test_shared_docs.py`).

## `shared-docs`

Compares the branch with the merge base of `origin/main` and reports edits to
**pre-existing** shared docs. New files always pass. Shared docs are
`README.md`, `AGENTS.md`, `context/*.md` and `docs/*.md` (matched with
`fnmatch.fnmatchcase`, where `*` also crosses `/`: `docs/*.md` covers
`docs/a.md` and `docs/x/a.md`, while `context/*.md` covers `context/a.md` and
`context/x/a.md`; `docs/**/*.md` would miss top-level `docs/a.md`).

- `warn`: a doc loses more than 20 lines, or has more than 60 changed lines
  (added plus removed). A rewritten line counts as one removed and one added.
- `fail`: `context/status.md` is edited inside a Forge workspace. Status belongs
  in Kata and the PR.
- A `warn` does not block delivery. A `fail` does.

Next steps the report gives:

1. Put new material in a new file and link it with one line.
2. Restore main's text for lines you did not need to change.
3. Update the branch with `origin/main` (additive merge; rebase only when the owner asks).

## `rebase-needed`

`warn` when the branch is behind `origin/main` and a file the branch edits also
changed on `origin/main`. Update the branch before review.

# Working agreements

- Read `context/project.md`, `context/tools.md`, and `context/status.md` before
  working. Keep `context/*.md` concise and affirmative rather than prepending
  chronological logs or negative disclaimers. The owner session updates
  `context/status.md`; Forge workspaces report status in Kata and the PR.
- Ask before consequential assumptions. Prefer simple code and a useful,
  maintainable result over extensive prose or fast delivery.
- Work incrementally; verify actual behavior before claiming completion.
- Before pushing or creating/updating a PR, run the repository's CI lint,
  format-check and static-analysis commands with its pinned tools. Rerun after
  code changes or conflict resolution. Record commands and results in the PR
  or Kata; resolve failures before ready-for-review publication. Report missing
  tools or unresolved failures as blockers; use a draft PR only for handoff.
- Use native `kata` commands and repository `.kata.toml` bindings for tasks.
  Search before creating, claim before working, and close only with verified
  completion/evidence.
- Before drafting Kata tasks from Jira tickets, read `context/jira-intake.md`.
- Optional MCP uses native `kata mcp serve`; load the relevant `kata.load_*`
  section and rediscover tools.
- Preserve upstream history, licenses, and local changes. Read a submodule's
  instructions before editing it.
- Common workflow rules (review budget, testing scope, scratch files, plans,
  shared docs, preflight) live in `scripts/pi-coder-contract.md`, which Pi and
  Copilot load; other readers follow the short rules here and the details in
  `context/engineering-workflow.md`.
- In Kenn Forge workspace sessions (`AGENTS.override.md` present or
  `KENN_FORGE_RUNTIME_SESSION_KEY` set), edit and commit only in the workspace
  worktree, then push its branch (`git push -u origin HEAD`) and create or
  update a GitHub pull request (`gh pr create` / `gh pr edit`) without asking;
  Forge links that PR to the workspace from its branch. Changes another
  repository needs go on a feature branch and PR there. Register those PRs with
  `kenn_forge_add_workspace_target`, worked Kata tasks with
  `kenn_forge_add_workspace_kata_target`, and confirm with
  `kenn_forge_list_workspace_targets`. Outside a Forge workspace, commit
  completed work locally and push a feature branch or open a PR only with
  explicit owner approval.
- Never commit to, push, or offer to push `main`, and never merge a PR; merging
  is the owner's. Keep private assets out of Git.
- Keep temporary specs/plans in ignored `.local/plans/` or Kata. Before
  delivery, document shipped usage following
  `context/engineering-workflow.md#writing-context-and-instructions`, then
  remove them.
- For Pi `subagent` dispatches, omit `model` or pass `model: "inherit"` (or an
  active `usai/*` model from `pi/models.json`), and omit `model` on
  `action: "resume"`. Use `reviewer` subagents only for Superpowers per-task
  spec/code review; use the native `roborev` CLI and batched post-commit hooks
  for commit and branch reviews.
- Treat roborev findings as unverified claims: fix only confirmed, task-scoped
  findings, run at most one branch review plus one verified fix pass per
  delivery, and hand recurring or out-of-scope findings to the owner. The
  enforced budget and dispositions are in
  `context/engineering-workflow.md#bounded-delivery-review-and-dispositions`.
- Librarian and its corpus are owner-only and optional; never make code or
  setup require them (see `context/project.md`).
- Keep configuration repeatable and secret-free. Never place credentials in
  Git, chat, logs, command arguments, or upstream checkouts.
- Require explicit approval before changing global settings or exposing
  services outside loopback. Use isolated local state and loopback for smoke
  tests, and shut down experimental processes when finished.

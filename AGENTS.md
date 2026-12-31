# Working agreements

- Read `context/project.md`, `context/tools.md`, and `context/status.md` before
  working. Keep `context/*.md` concise and affirmative rather than prepending
  chronological logs or negative disclaimers. The owner session updates
  `context/status.md`; Forge workspaces report status in Kata and the PR.
- Ask before consequential assumptions. Prefer simple code and a useful,
  maintainable result over extensive prose or fast delivery.
- Keep changes, plans, reviews, and recommendations inside the requested task or
  ticket scope; ask before expanding scope, changing adjacent code, or proposing
  extra work. Fix or recommend actions only for problems observed in code,
  tests, logs, or a reproduced run. Do not add guards, fixes, or follow-up
  suggestions for hypothetical issues you have not hit.
- Verify only what you changed, with the narrowest test that would catch a real
  failure. Do not run host checks (`accept`, `verify-*`, `smoke.py`,
  `tool-health.py`, evals) unless the task is about that subsystem or a command
  just failed.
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
- In a Kenn Forge workspace, follow the `forge_workspace` section Pi loads; it
  defines delivery. Outside one, commit locally and push or open a PR only when
  the owner asks.
- Review budget, lint-before-push and plan rules are in
  `scripts/pi-coder-contract.md`.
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
- Librarian and its corpus are owner-only and optional; never make code or
  setup require them (see `context/project.md`).
- Keep configuration repeatable and secret-free. Never place credentials in
  Git, chat, logs, command arguments, or upstream checkouts.
- Require explicit approval before changing global settings or exposing
  services outside loopback. Use isolated local state and loopback for smoke
  tests, and shut down experimental processes when finished.

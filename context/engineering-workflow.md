# Engineering workflow and prompt boundaries

## Core workflow loop

1. **Discover and claim in Kata**: inspect ready issues (`kata ready --no-label blocked --no-label deferred --agent`), read the issue (`kata show <id>`), and claim it (`kata claim <id>`) before editing code.
2. **Execute in an isolated worktree or checkout**: launch a Forge workspace (`Pi (Sonnet)`) or work in the bound repository checkout using `scripts/pi-local.py` or Copilot CLI.
3. **Validate incrementally**: run targeted unit/integration tests for each change and commit coherent slices locally.
   Script tests that need a private `local_env.STATE` or home call `test_support.private_environment(self, ...)` (`scripts/test_support.py`) instead of patching `STATE`, `HOME` and `pwd.getpwuid` by hand; it never touches the real home.
4. **Review with a bounded delivery pass**: native `post-commit` hooks batch every 5 commits (`post_commit_batch_size = 5`) into background `roborev` jobs and `pre-push` flushes unreviewed commits. Apply the review and disposition rules below before delivery.
5. **Run `./engineer preflight`** (`python3 scripts/workflow-gates.py preflight`) before delivery for a read-only readiness report and its `next_steps`. **Complete the Forge workspace PR and register targets**: in a Kenn Forge workspace (`AGENTS.override.md` present or `KENN_FORGE_RUNTIME_SESSION_KEY` set), edit and commit only in the workspace worktree (other repositories get a feature branch and PR, never a `main` commit), then always finish verified work by pushing the workspace branch (`git push -u origin HEAD`), creating or updating the GitHub PR (`gh pr create` / `gh pr edit`) without stopping on `finishing-a-development-branch`'s local-merge menu, and registering what Forge does not link from the branch (other-repository PRs, extra stacked PRs, worked Kata/GitHub items) via `kenn_forge_add_workspace_target` and `kenn_forge_add_workspace_kata_target` (confirming with `kenn_forge_list_workspace_targets`). This flow is pre-authorized: agents never ask to push `main` or merge a PR; they open a PR instead (outside a workspace, only after owner approval, and still as a feature branch + PR).
   Preflight also warns on large edits to existing shared docs and on branches that need an update from `origin/main` (`context/shared-docs-check.md`).
6. **Close in Kata with evidence**: record test, commit, and PR evidence in Kata (`kata close <id> --reason "..."`) and, in the owner session, update `context/status.md` when a milestone completes.

## Subagents vs. `roborev`

- **Pi `subagent` tool (`pi-subagents`)**:
  - Settings and profile routing are in `context/tools.md` ("Pi and subagent configuration").
  - Background subagent runner processes (`PI_SUBAGENT_CHILD=1` / `PI_SUBAGENT_RUNNER_PID`) are isolated by `forge-workspace/` so they do not inherit `forge_workspace` delivery prompts, fire Forge session hooks, or receive the full Superpowers bootstrap.
  - When calling `subagent` with `action: "run"`, `action: "chain"`, or
    `action: "parallel"`, omit `model` or set `model: "inherit"` (or an active
    `usai/*` model ID).
  - When calling `subagent` with `action: "resume"`, always omit `model` (`resume`
    reuses the existing session's model and rejects `model` overrides).
  - Use the `reviewer` subagent profile only when a Superpowers implementation
    skill (`subagent-driven-development` or `executing-plans`) checks a task
    against its task spec before moving to the next task.
- **Native `roborev` CLI and Git hooks**:
  - Handles repository commit and branch code reviews (`roborev status`,
    `roborev show <job_id>`, `roborev review --branch --wait --min-severity medium`)
    with `review_min_severity = "medium"`, `refine_min_severity = "medium"`, and
    `fix_min_severity = "medium"`.
  - Let native hooks enqueue reviews during development; consume the results
    rather than launching manual dirty-review loops before every commit.

### Bounded delivery review and dispositions

Inspect existing reviews first (`roborev list`, `roborev show <job>`). Reuse
evidence that covers unchanged reviewed code. Otherwise run
`roborev review --branch --wait --min-severity medium` at most once per delivery,
followed by at most one focused fix pass for confirmed task-scoped
medium/high/critical defects. Make additive fix commits and verify actual
behavior with targeted tests; severity filtering removes low findings from
delivery gates.
The Pi Forge-workspace extension (`scripts/pi-extensions/forge-workspace/`)
enforces the allowance for bash `roborev` commands; see "Enforced review
budget" below.

Do not launch another review just to get a passing verdict. Record reviewed
revision, job IDs, dispositions, fix commits, verification, and any handoff in
Kata so reloads, resumes, and skill transitions reuse evidence and do not
restart the allowance. Background reviews of fix commits do not authorize
another automatic fix pass. A later delivery with new implementation changes
may need fresh review; a review fix or PR-description edit does not reset this
delivery's allowance.

- Treat findings as claims: confirm presence, reachability, and task scope
  before changing code. Low findings do not require fixes or block delivery.
- Record each disposition with `roborev respond <job>`, justifying every
  skipped finding. Close a review with `roborev close <job>` only when all actionable findings are fixed with
  evidence or confirmed stale/invalid. A disposition does not require a new
  passing model verdict.
- Leave valid out-of-scope findings open and ask the owner; they do not
  automatically expand the task or block its publication.
- Hand recurring or unresolved confirmed findings to the owner instead of
  repeating review/fix passes. Pause publication and task completion for
  unresolved task-scoped medium/high/critical defects. A failed or unavailable
  review is not passing evidence; report the gap and ask the owner rather than
  repeatedly enqueueing reviews.

#### Enforced review budget

- Pi counts full-branch reviews (`roborev review --branch`, `--since` or a
  commit range) per workspace branch in `forge-roborev-budget.json` inside
  the worktree's git directory, so the count survives reloads, resumes, new
  sessions and skill transitions. The first is allowed. A second, and
  `roborev refine` or `roborev fix` without a job ID, is blocked unless the
  human confirms in the Pi UI; print/JSON sessions always block.
- After the first review, a fix pass addresses only the findings recorded in
  that job. Verify with `roborev respond <job>` dispositions plus targeted
  tests, or at most `roborev review <sha>` of the fix commit (also
  `--dirty` or the default HEAD review); never a fresh full-branch review.
- When a fix-commit review reports medium-or-higher findings outside the
  originals, Pi appends a notice: do not action them, record them with
  `roborev respond` and hand them to the owner. A finding that recurs from
  the original review is reported as recurring.
- Either case, or a blocked further branch review, arms the loop self-check:
  Pi adds a prompt to the Forge workspace policy telling the agent to stop,
  assess whether it is in a review loop and needs a human, summarize open
  findings (job IDs, severity, location, disposition) and hand off by PR
  comment, Forge or Kata. The flag persists with the budget. The stop covers
  further reviews and fix passes, never publication: the agent still pushes
  the workspace branch (`git push -u origin HEAD`) and creates or updates the
  PR (`gh pr create` / `gh pr edit`) with the dispositions summarized when
  every remaining finding is out of scope, stale or disputed, or as a draft PR
  (`gh pr create --draft`) while a confirmed task-scoped medium/high/critical
  defect is unresolved, so completed work is never left only on a local
  branch.
- Copilot has no runtime hook (the `roborev agent-hook` was not installed by
  owner choice), so it follows this policy as prose only.

`review_min_severity` changes which findings fail a review, not what the model
reports. `auto_close_passing_reviews` closes passing jobs; it does not resolve
failing jobs or bound review loops.

## PR evidence by change type

Before publishing a PR, run `python3 scripts/demo-capture.py classify` and post
the evidence it names with `demo-capture.py publish` (pre-approved, synthetic
data only):

- **UI changes:** a captioned walkthrough GIF (`capture --walkthrough`).
- **API changes and tests:** a plain statement of the data used, the exact
  command that tested it (rerunnable with modified data through
  `EVIDENCE_DATA`) and the output (`evidence`).
- **Backend bug fixes:** the same, with output before and after
  (`evidence --before <merge base>`).
- **Docs only:** no evidence comment.

The Forge workspace Pi extension enforces this only for tickets that need it.
After a successful `gh pr create`, it checks the workspace task (`KATA_REF`)
and classifies against the PR's `--base` (default `origin/main`).
If the task has `jira.key` metadata (set by `jira-intake.py`) or the
`evidence` label, it runs `classify` and appends the evidence needed, with
ready `capture --walkthrough` / `evidence --before` / `publish` commands
(using the Engineer runtime's `demo-capture.py`, so they work in any repository), to
the tool result. Owner-requested tasks without either marker are untouched.
The hook only advises, and does nothing if `kata` or `classify` fails.
Opt a task in with `kata label add <id> evidence`.

Details: `context/demo-capture.md#pr-evidence-by-change-type`.

## Loaded policy by surface

Each Pi surface loads one policy set; check it with
`python3 scripts/local_env.py verify-pi-policy [--cwd PATH]` (no model call).

| Surface | Loaded policy |
|---|---|
| Private Pi (`scripts/pi-local.py` in a checkout) | private `.local/environment/pi/AGENTS.md` (installed coder contract), the repository `AGENTS.md`, Superpowers skills and bootstrap, `pi-subagents` |
| Forge-launched Pi (`pi-sonnet`, `pi-argon`) | the same coder policy with the Forge-generated `AGENTS.override.md` in place of the root `AGENTS.md`, plus the `forge_workspace` section and skill overrides from `forge-workspace/` |
| roborev structured review (`--json-schema`) | Pi's base prompt, the roborev prompt with `.roborev.toml` `review_guidelines`, read-only tools and the pinned schema extension only |

`pi_launch()` isolates every structured review with `--no-context-files
--no-extensions --no-skills --no-prompt-templates --no-mcp` and loads the
tracked `scripts/pi-extensions/json-schema.ts` extension by path, so reviewers stay
independent and read-only and never inherit coder commit, fix, push or planning
duties. Coder responsibilities (clarifying, checkpoint commits, additive review
fixes, evaluating task-scoped roborev findings, removing temporary plans) live
once in the tracked coder contract `scripts/pi-coder-contract.md`; `setup`
installs it as the private `pi/AGENTS.md` and `verify-pi-policy` fails when the
installed copy drifts. Forge delivery (push, PR, target registration) lives in
the `forge_workspace` section of `forge-workspace/`; Superpowers supplies
TDD, design, planning and verification discipline.

### Source guidance dispositions

| Source | Adopted in the coder contract | Left out |
|---|---|---|
| [Clanker Constitution v2026.08.11](https://github.com/kenn-io/constitution) (CC BY 4.0) | request as contract, ask only on consequential gaps, never amend, preserve others' work, verify with fresh evidence, human merge | `CLAUDE.md` and memory rules (Pi loads `AGENTS.md`); the full text stays in the inactive `context/prompt-drafts/` example |
| [Kent Beck, Augmented Coding (2025)](https://newsletter.kentbeck.com/p/augmented-coding-beyond-the-vibes) | small red/green/refactor steps, separate structural and behavioral commits, keep tests meaningful | the `plan.md`/"go" protocol (Kata holds tasks), Rust preferences, full-suite runs after every edit |
| [Wes McKinney, agentic engineering (2026)](https://wesmckinney.com/blog/agentic-engineering-aug-2026/) | human-owned intent, design and publication; agents execute | role pipelines (Forge workspaces and Superpowers cover execution) |
| [Richard Gill, Pi setup](https://github.com/richardgill/pi-extensions/blob/main/PI_SETUP.md) | automatic project trust (already seeded in `pi/trust.json`) | his extensions and tmux orchestration (Forge owns workspaces and sessions) |

## Task-bound evidence before acting

When a Librarian is bound (owner install only today) and a task depends on
business requirements, collect one `engineer.task-context/v2` packet with
`engineer-context collect` and read its report. Treat the packet as an observation, not authorization: a ready
packet records that required evidence was present at observation time, not that
an assertion, review or approval exists.

Recheck with `engineer-context revalidate` immediately before acting, and stop
when it reports blocked. A corrected source passage or a changed Librarian
binding must block, because a historical packet is never rewritten to follow
current provider state. Required missing scope blocks readiness; optional gaps
are reported but do not. When the change crosses repository boundaries, locate
the affected edges with `engineer-context seams` before editing.

Packets and revalidation receipts can carry restricted source text and exact
code locations. Keep them in private paths such as ignored `.local/`, never in
Git, chat, logs or command arguments. Publishing restricted evidence, using a
real corpus or ticket, or running model traffic against it needs separate owner
authorization.

## Writing context and instructions

- Write `AGENTS.md`, `README.md`, `context/*.md`, and `.roborev.toml`
  `review_guidelines` in **affirmative, current-state language** (state what the
  code and operator should do now).
- Avoid negative-constraint lists (`"X is NOT Y"`, `"do NOT treat X as Y"`) that
  pollute LLM attention with out-of-scope concepts.
- Update `context/project.md`, `context/tools.md`, and `context/status.md` in
  place rather than prepending dated session logs. The owner session maintains
  `context/status.md`; Forge workspaces report status in Kata and the PR.
- Write documentation so that parallel Forge workspaces merge cleanly. Many
  workspaces branch from the same `main`, and edits to the same lines of a
  shared document are the most frequent cause of merge conflicts.
  - Document a new capability in a new file named for it (`context/<topic>.md`,
    `docs/<area>/<topic>.md`), and add at most a one-line link to it in an
    index, in sorted position.
  - Edit an existing shared document only where the change makes its text
    wrong, and change only those lines. Keep all other text byte-identical:
    same wording, order, wrapping and table layout.
  - Keep progress, history and measurements in Kata comments and PR text.
  - The installed coder contract (`scripts/pi-coder-contract.md`) carries the
    same rules for every Forge-launched Pi agent.

## Kata to Forge pickup

- **Kata (`http://127.0.0.1:17777/kata`)** is the authoritative task tracker.
- **Forge (`http://127.0.0.1:18091/`)** maps local repositories to Kata
  projects via **Settings > Kata project mappings** (see `docs/advanced.md`,
  "Initialize the platform in another repository").
- Picking up a Kata task in **Forge > Workspaces > New workspace** creates an
  isolated Git worktree and seeds the initial agent prompt with the Kata issue
  ID, title, and description. Status transitions (`claim`, `close`) remain
  explicit in Kata (`kata claim <id>`, `kata close <id>`).

## Private provider onboarding

- **Pi (`usai`)**: configured in `.local/environment/pi/models.json` and
  `settings.json` via `python3 scripts/local_env.py set-key` and
  `configure-provider`. The API key is stored at
  `.local/environment/secrets/usai-api-key` (`0600`) and read on demand via
  `!python3 <checkout>/scripts/usai-key.py` (private and global Pi alike); the key
  is never exported as `USAI_API_KEY`, and the Forge PR-summary extension gets it
  from Pi's model registry.
- **GitHub CLI (`gh`)**: isolated under `.local/environment/gh/` via
  `./scripts/gh-local.py auth login`.
- **Copilot CLI**: teammates who choose it at install run `./engineer copilot`,
  which uses USAi through bring-your-own-key in a private `COPILOT_HOME`
  (Claude models only). A user's own `~/.copilot` and license are untouched.

## Prompt, temporary-plan, and publication gate verification

`python3 scripts/workflow-gates.py` checks these gates without model traffic:
`check-prompts --surface <private_pi|forge_workspace|roborev_review>` (prompt
and tool isolation), `check-plans --repo . --base main` (no temporary plans
under `.local/plans/` or `docs/superpowers/`), `check-publication` (read-only
review, additive fixes, human-only `main` push and PR merge) and `demo` (an
end-to-end synthetic task). Usage: `docs/advanced.md`, "Maintenance".

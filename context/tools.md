# Tools and environment reference

## Services and systemd units

All four persistent services run under user systemd and bind to `127.0.0.1`.
Unit names use `unit_prefix = "engineer"` from `environment.json`. Loopback
URLs are in `README.md` ("Everyday commands"); API and MCP ports in
`docs/advanced.md` ("Services").

| Service (running version) | Systemd unit | Persistent data under `.local/environment/` |
| --- | --- | --- |
| Kata (`v0.27.0-75-gc00b1770`) | `engineer-kata.service` | `kata/kata.db` |
| roborev (`v0.79.0-73-g31e2fa3c`) | `engineer-roborev.service` | `roborev/config.toml`, `roborev/reviews.db` |
| AgentsView (`v0.52.0-124-g72ecca030`) | `engineer-agentsview.service` | `agentsview/data/sessions.db` |
| Forge (`v0.12.0-62-g0fab4952f`) | `engineer-forge.service` | `forge/config.toml`, `forge/forge.db` |

`scripts/local_env.py` re-exports the one home of each service, port, model and key name
(`scripts/env_core.py`, `scripts/usai.py`; layout in `context/local-env-modules.md`):
`SERVICES` (start order), `UNITS`, `DASHBOARDS`/`dashboard_links()`, `USAI_BASE_URL`,
`DEFAULT_CODER_MODEL`, `DEFAULT_REVIEWER_MODEL`, `ARGON_MODEL`, `dev_tool_mcp_servers()`
(the Kata and Forge MCP blocks Pi and Copilot share) and `usai_key_path()`/`save_key()`.
Other scripts import them. The Forge extension cannot import Python, so it keeps
`pi-extensions/forge-workspace/constants.ts`, which `scripts/test_drift.py` checks against them.

All ports derive from `DEFAULT_PORTS` in `scripts/local_env.py` plus
`ENGINEER_PORT_OFFSET` (default `0`). `setup` saves a nonzero offset as
`port_offset` in `environment.json`; every writer (Forge/roborev/Kata configs,
`pi/mcp.json`, `KATA_SERVER`/`KENN_FORGE_API_URL`), unit, probe, `smoke.py`, and
`dist/install.py` uses the shifted ports. A second WSL2 distro shares this
`127.0.0.1`, so it uses offset `1000` (`docs/try-in-a-second-wsl-distro.md`).

AgentsView prices guarded and underscore USAi deployments through
`custom_model_pricing.<model>.price_as` in `agentsview/config.toml`.
`local_env.py configure-agentsview-pricing` (run by `dist/install.py`)
appends the `USAI_PRICE_AS` mappings and refuses conflicting entries.

AgentsView tracks Direct API sessions (`[agents.direct-api]` in
`agentsview/config.toml`) from `~/.agentsview/direct-api` in the real home and
`<state>/home/.agentsview/direct-api` for the service's home; `configure-tracking`
and `configure-private-pi-tracking` write both, and fresh private installs also
track private `./engineer copilot` sessions under `<state>/copilot`. The
agentsview submodule URL is upstream `kenn-io/agentsview`, and its pin tracks
upstream `main`.

`base_environment()` passes CA and proxy variables through to Forge, Pi agents and
services and defaults the CA variables to the system bundle shared with
`host_setup.SYSTEM_CA_BUNDLE` (`docs/advanced.md#tls-inspecting-corporate-proxies`).

Check live health across all four services with:

```sh
python3 scripts/local_env.py status
```

Verify a whole host read-only with `python3 scripts/local_env.py accept
[--repo PATH ...]` (PASS/FAIL per check, nonzero until every check passes;
needs a login shell for `systemctl --user`).

The coder contract is `scripts/pi-coder-contract.md`; `setup` installs it as
the private `pi/AGENTS.md`. `verify-pi-policy [--cwd PATH]` (see
`context/engineering-workflow.md#loaded-policy-by-surface`) checks the policy
that coder and review Pi load.

`setup` without `--forge-binary` keeps the saved Forge binary (and so Pi's `kata` and
`kenn-forge` MCP entries); `--without-dev-tools` removes them, and the installer and
`scripts/upgrade.py` pass the matching flag. `accept` fails `dev-tools-config` when Forge
service markers exist but `environment.json` records no binary. `node
scripts/verify-forge-tools.mjs PI_EXECUTABLE AGENT_DIR` proves a fresh Pi client can call the
Kata and Forge target tools. After `gh pr create` the Forge workspace extension
(`pr-association.ts`) reads the workspace targets and appends a `Forge PR association` note
(Verified or NOT verified, never a republish); recovery is in
`docs/advanced.md#forge-pr-association`.

Check a Forge Kata workspace's task, Pi, AgentsView and roborev linkage with
`python3 scripts/local_env.py verify-handoff WORKSPACE_ID [--commit SHA]`.
Linkage is joined by Kata issue UID, worktree path, branch, Pi session ID and
commit SHA; Kata workspaces show reviews only through the roborev hook and
review page (no Forge Reviews tab), reported as `GAP native-review-ui`.

## Windows desktop shortcuts

User-facing behavior is in `README.md` ("Windows desktop shortcuts").
`./engineer install` (WSL only) calls `desktop.sync` (`scripts/desktop.py`),
which runs the vendored `windows/shortcuts.ps1` through `powershell.exe` with a
JSON plan; each shortcut runs `./engineer launch <action>`. Names (prefixed
`SHORTCUT_PREFIX`), actions and icons live in `scripts/desktop.py`; web page
links come from `engineer.dashboard_links()`. The manifest records the names
(`shortcuts`); uninstall removes only those and the known names.
`windows/shortcuts.ps1` is owned by
`GSA/pocket-engineer`; `windows/shortcuts.source` pins its commit and SHA-256 and
`scripts/test_desktop.py` checks the copy. To change it, change and merge it
there, copy it here, update the pin.

## CLI binaries and wrappers

- `kata` (`~/.local/bin/kata` -> `<checkout>/kata/kata`):
  use directly in any repository with a `.kata.toml` binding (`kata list --agent`,
  `kata ready --no-label blocked --no-label deferred --agent`, `kata show <id>`,
  `kata claim <id>`, `kata close <id> --reason "..."`).
- `roborev` (`~/.local/bin/roborev`): `~/.roborev` symlinks to
  `.local/environment/roborev`, so native `roborev status`, `roborev tui`,
  `roborev review`, and `roborev init --no-daemon` talk directly to the
  `127.0.0.1:17373` daemon.
- `python3 scripts/pi-local.py`: runs Pi with `PI_CODING_AGENT_DIR` set to
  `.local/environment/pi`, loading the isolated USAi models, MCP servers
  (`kata`, `kenn-forge` on `127.0.0.1:18092/mcp`, and `the-librarian` /
  `<instance>-librarian` only where a Librarian is bound),
  Superpowers skills, `pi-subagents`, and `extensions/forge-workspace/`
  (which loads `AGENTS.override.md` / Forge `SessionStart` context, overrides
  `finishing-a-development-branch` to push + create PR + register Forge targets,
  and posts live agent activity hooks via `KENN_FORGE_RUNTIME_SESSION_KEY`).
  It exports `KATA_REF` (caller value, else the `Qualified ID` of a Kata-task
  `AGENTS.override.md`) for the native attention-only adapter
  `extensions/kata.js` that `install-pi-extensions` writes with
  `kata agent-hook install pi` (contract removed; AGENTS policy carries it).
  Start sets `work.attention ok`; `/quit` or SIGHUP sets `needs-human`
  "session ended without hand-off" unless the agent already handed off;
  `/reload`, Escape and `pi --session <id>` resume keep or restore `ok`.
- `python3 scripts/gh-local.py`: runs `gh` with `GH_CONFIG_DIR` set to
  `.local/environment/gh` so Forge and operator GitHub checks share isolated
  authentication.
- `python3 scripts/tool-health.py [--cwd DIR] [--project NAME]`: read-only check
  of Kata daemon reachability, the directory's Kata project binding and
  Librarian index freshness; prints a `fix:` line per failure (exit 1). Run it
  when a `kata` or Librarian MCP call fails before retrying.
- `python3 scripts/workflow-gates.py preflight [--repo PATH] [--base REF]
  [--kata REF] [--workspace ID] [--json]` (also `./engineer preflight`): one
  read-only, model-free delivery readiness report; exit 0 ready, 1 blocked
  (`scripts/preflight.py`, schema `engineer.preflight/v1`). It reuses
  `check-plans`, `demo-capture.py classify`, `tool-health.py` checks, the
  `forge-roborev-budget.json` budget file, `roborev job list`, `kata show` and
  Forge's workspace and targets API, and enqueues, claims or registers
  nothing. Run it once before `git push`; agents follow its `next_steps`.
- `python3 scripts/bounded-run.py run|wait|status|stop`: owned command with a total
  deadline, durable log, exit status and process-tree cleanup; usage in
  `context/bounded-waits.md`.
- `scripts/tool-failures.py`: mines Pi and Copilot session history for failed tool
  calls by tool and cause; the latest report and fixes are in
  `context/tool-failures.md`. The Forge extension appends a `Recovery:` line to
  failed tool results for the recurring causes (`recoveryHint`).
- `scripts/jira-intake.py`: manual one-ticket Jira XML export to approved Kata
  tasks (`init`, `check`, `record --apply`); contract in `context/jira-intake.md`.
- `local_env.py configure-librarian`: usage and `--audit` flags are in
  `docs/advanced.md` ("Optional: connect a Librarian instance"). It probes
  `librarian-mcp --help`, defaults to `the-librarian` on fresh installs, keeps
  existing `<instance>-librarian` bindings and reports unmanaged ones.
  `scripts/verify-audit-binding.mjs` checks a fresh Pi client against the audit log.
  Both verify scripts start that client through `scripts/pi-headless.mjs` (`withPiSession`, `pollUntil`).
- `engineer_context.librarian.child_environment()`: the task-bound evidence
  consumer starts `librarian-mcp` with the MCP SDK's safe defaults plus locale,
  home and virtualenv variables only; tokens and keys in the host environment
  do not reach it.
- `scripts/decision-trail.py`: read-only per-task retrospective into
  `.local/decision-trail/` joining Kata, intake approval, audit log, Forge
  workspace, Pi session, git, roborev and `gh`; absent links print `MISSING`.
- `python3 scripts/demo-capture.py`: PR evidence by change type: `classify`
  the diff, UI walkthrough GIFs (`capture --walkthrough`, `walkthrough`), API
  and backend test evidence (`evidence`, with `--before` output), and `publish`
  as a verified PR comment; plus `import`, `handoff`, `cleanup`, `doctor` and
  `smoke`. Bundles in ignored `.local/demos/`. Contract in
  `context/demo-capture.md`.
- `python3 scripts/terminal-local.py`: manages persistent local `pi` and
  `copilot` tmux sessions via `.local/environment/runtime/terminal/tmux.sock`.

## Pi and subagent configuration

Pi is pinned by `PI_VERSION` in both `scripts/env_core.py` and
`dist/install.py`; `verify_pi()` rejects any other `--version`. When the saved
`pi_executable` is upgraded in place, rerunning `setup` with the same arguments
rewrites only the stale `pi_version` in `environment.json` after `verify_pi()`
passes; any other saved difference still aborts without mutation.

`scripts/local_env.py` writes `default_pi_subagents_settings()` into
`.local/environment/pi/settings.json` (and mirrors it in `~/.pi/agent/settings.json`
for standalone `pi` invocations), populates all 26 advertised USAi chat models
into `.local/environment/pi/models.json` (excluding embedding models
`cohere_english_v3`, `cohere-v4` and `text-embedding-005`), and supports opposite-family
adversarial pairing via `--review-model`:

- `defaultProvider`: `"usai"`
- Coder default (`usai.json.model` / `pi/settings.json.defaultModel`): `"claude-sonnet-5.5"`
- Forge coder launch targets (`forge/config.toml`): `key = "pi-sonnet"` (`Pi (Sonnet)`, the saved coder model) and `key = "pi-argon"` (`Pi (Gemini 4 Argon)`, `"gemini-4-argon"`). Builtin `pi`, `claude`, `codex`, `gemini`, `opencode` and `aider` are disabled; `LEGACY_FORGE_PI_KEY`/`LEGACY_FORGE_PI_LABEL` in `scripts/local_env.py` only drive `migrate_forge_agents()`, which `setup` and `configure-provider` run on an existing file. Each profile's `env` records `KENN_FORGE_TARGET_KEY`, `ENGINEER_MODEL`, `ENGINEER_MODEL_CONTEXT_WINDOW` and `ENGINEER_MODEL_MAX_TOKENS` from `resolve_model_limits()`; `pi_launch()` applies them up to the tracked limits
- Model limits: `usai-models.json` keeps `models` plus provider-advertised `model_limits`; `USAI_MODEL_LIMITS` caps Claude 5.x at 400k, GPT Sol at 272k and `gemini-4-argon` at 200k (32k output each); `resolve_model_limits()` combines them for `pi/models.json`, Forge `env` and Copilot
- Reviewer default (`usai.json.review_model` / `roborev/config.toml`): `"gpt-6.1-sol-latest-guardrails-defaultv2"`
- Subagent `defaultModel`: `"inherit"`
- Subagent `toolActivation`: `"eager"`
- `modelScope.allow`: `["inherit", "usai/*"]`
- Built-in profiles (`delegate`, `oracle`, `scout`, `worker`): `model: "inherit"`;
  `reviewer` routes to `usai/<review_model>` when a paired `review_model` is configured in `usai.json` (otherwise `"inherit"`).
- External-CLI and web-access builtin profiles (`claude-code`, `claude-code-writer`, `codex-exec`, `codex-exec-writer`, `cursor-agent`, `cursor-agent-writer`, `evidence-auditor`, `researcher`): disabled (`disabled: true`, `advertise: false`) in the isolated USAi-only profile.
- Tool overrides (`PI_SUBAGENT_DESCRIPTIONS`): instruct agents to omit `model`
  or pass `"inherit"`, omit `model` on `action: "resume"`, and keep Superpowers
  `reviewer` subagents separate from native `roborev` CLI reviews.
- Worktree isolation (`forge-workspace/subagents.ts`, Forge workspaces only): a
  `subagent` call that launches `worker` or `delegate` (directly or in a
  `parallel` fan-out) gets `worktree: true` unless it sets `worktree` or
  `isolation` itself. `PI_SUBAGENTS_WORKTREE_DIR` defaults to
  `.local/environment/pi/subagent-worktrees`. `scout`, `oracle`, `reviewer`,
  management actions and `workflow: true` scripts are unchanged. The parent
  checkout must be clean. Each child's work comes back as a patch plus a
  `Worktree handoff` JSON; the parent applies it with `git apply --3way`, then
  verifies and commits. Foreground runs remove the child worktree and branch.

## roborev configuration and hooks

- Global config (`.local/environment/roborev/config.toml` via `~/.roborev`):
  `server_addr = "127.0.0.1:17373"`, `default_agent = "pi"`,
  `pi_cmd = "<checkout>/scripts/pi-local.py"`,
  `default_model = "gpt-6.1-sol-latest-guardrails-defaultv2"`,
  `review_model = "gpt-6.1-sol-latest-guardrails-defaultv2"`,
  `review_min_severity = "medium"`, `refine_min_severity = "medium"`,
  `fix_min_severity = "medium"`, `auto_close_passing_reviews = true`.
  `setup` adds missing defaults to existing private configs while preserving
  explicit overrides, model routing, and unrelated settings.
  `scripts/local_env.py:pi_launch()` accepts `--model` only when it matches the
  configured `usai.json` coder `model` or `review_model` and validates opposite
  Claude/OpenAI model families in `validate_roborev_config()`.
- Per-repository `.roborev.toml` (written by `init-repo` / `./engineer add-repo`
  from `scripts/templates/roborev.toml`):
  - `agent = "pi"`, `review_reasoning = "standard"`
  - `review_min_severity = "medium"`, `refine_min_severity = "medium"`, `fix_min_severity = "medium"`
  - `post_commit_batch_size = 5`
  - Concise, affirmative `review_guidelines`
- Hooks: native `roborev init --no-daemon` hooks (`post-commit`, `post-rewrite`,
  `pre-push`) in each repo's `.git/hooks/`. Global `core.hooksPath` and Copilot
  CLI's `~/.copilot/hooks/agenthook.json` remain unset/removed to prevent
  recursive review loops.
- Forge workspace execution (`scripts/pi-extensions/forge-workspace/`, modules: `index.ts` hooks, `prompts.ts`, `shell.ts` tokenizer and the single `walkCommands` walker every guard uses (heredoc bodies are data, `-c` scripts recurse, wrappers are skipped), `exec.ts` (`tryExec`), `publication-guard.ts` PR-merge gate, `roborev-budget.ts`, `pr-summary.ts`, `pr-association.ts` (post-publication Forge link read-back), `recovery.ts`, `subagents.ts`, `superpowers.ts` skill-name and bootstrap-marker matching, `forge-api.ts`; installed as a directory by `install_forge_extension()`):
  - Skill overrides key on the `name:` in a read `SKILL.md`'s frontmatter, not a path suffix; `scripts/test_drift.py` fails when the pinned Superpowers submodule's bootstrap marker or overridden skill names differ from this extension's copy, or when no override names are configured. Locally the submodule is optional and those checks skip; under CI (`GITHUB_ACTIONS`, or `ENGINEER_REQUIRE_SUPERPOWERS=1`) a missing or off-pin `superpowers` checkout fails, and the `python` job initializes only that gitlink (`git submodule update --init --depth 1 -- superpowers`). `local_env.py list-models` warns about discovered models whose family `usai_model_family` cannot classify; `llama` is classified but deliberately not adversarial-eligible (pinned by a test).
  - Preserves `KENN_FORGE_RUNTIME_SESSION_KEY` across `scripts/pi-local.py` (with API fallback by workspace ID) so Forge tracks live Pi session activity.
  - Reports lifecycle to Forge's native Pi hook profile (`/api/v1/agent-hooks/pi`), so Forge resumes a saved conversation with `pi --session <id>`; workspace context still comes from the Claude `SessionStart` renderer without a runtime key. Only interactive (`tui`) sessions with a saved session file report; earlier events are held until Pi saves the file. Reports post in order.
  - Maps Pi events: `session_start` → `SessionStart` (`resume`/`fork`/`clear`, or `resume` when startup opens a saved file), turns → `UserPromptSubmit`/`PreToolUse`/`PostToolUse`/`Stop` (aborted turns also settle to `Stop`), dialogs during a turn → `Notification elicitation_dialog` (Forge `input`). `session_shutdown` sends `SessionEnd` only for replacement (`new`/`fork` → `clear`, `resume` → `resume`) or SIGTERM/SIGHUP (`other`, so Forge resumes instead of forgetting); `/quit` and `/reload` keep the conversation resumable.
  - Gates agent `gh pr merge` (including `gh-local.py` and `gh api .../pulls/N/merge`, through wrappers, subshells and `bash -c`) behind human confirmation in the Pi UI; print/JSON sessions always block. Pushing `main`/`master` is enforced by git, not by parsing shell: `local_env.py init-repo` installs a `pre-push` guard in each repository's common hooks directory (`scripts/repo_init.py`), shared by every worktree, which rejects the push unless a person types `yes` on `/dev/tty`. `accept --repo` reports a missing guard; GitHub branch protection is the backstop (README, "Initialize the platform in another repository").
  - Enforces the roborev review budget on bash `roborev` commands (`roborev-budget.ts`); rules in `context/engineering-workflow.md#enforced-review-budget`.
  - Filters parent repo `AGENTS.md` files from child worktrees under `.local/environment/forge/worktrees/`.
  - Overrides `superpowers:brainstorming`, `superpowers:writing-plans`, and `superpowers:finishing-a-development-branch` so workspace agents execute autonomously without mid-task approval stops, share the bounded delivery review policy in `context/engineering-workflow.md`, format PR descriptions via `gemini-4-argon` (recording body-free token usage as an AgentsView Direct API session file in `$AGENTSVIEW_DIRECT_API_DIR`, default `~/.agentsview/direct-api`), and register PR/Kata targets with Forge. Coder, finishing and formatter prompts share content-led guidance: no size tiers or paragraph/bullet quotas, concise prose for focused changes, optional lists/sections for independent concerns, and retained task references and actionable caveats.
  - Compresses allowed `bash` calls with RTK (`rtk.ts`): after the publication guard and roborev budget judge the original command, `rtk rewrite -- <cmd>` (exit 0 or 3) swaps in the compact form. PR create/edit and `roborev` commands are left alone, and the rewrite is skipped when `rtk` is absent, `RTK_TELEMETRY_DISABLED` is not `1`, `RTK_DB_PATH` is unset, or `ENGINEER_DISABLE_RTK=1`.
  - Runs repository lint checks before an agent `git push` (`lint-gate.ts`). Explicit `.engineer-lint.json` commands override detection; otherwise it detects Ruff, Go lint and package lint scripts. Failed checks and missing tools block the push. The coder contract also requires all relevant CI checks before PR creation/update; setup and handoff rules are in `context/forge-lint.md`.
  - Seeds `.local/environment/home/.gitconfig` and `.config/git/ignore`, and exposes `jq` (`.local/tools/jq-<version>/bin`) and shared Python test dependencies (`.local/tools/pydeps`) on `PATH`/`PYTHONPATH`.

## Task-bound evidence consumer

`engineer-task-context` (`src/engineer_context/`, CLI `engineer-context`, stdio
MCP `engineer-context-mcp`) is optional and needs a bound Librarian. It composes `engineer.task-context/v2` packets from the
Librarian MCP server, routed explicitly per `engineer.context-config/v2`. The
consumer never discovers providers, writes provider state, or mutates a task.
Shared helpers: `storage.read_bounded` (every budgeted read), `revalidate.build_collect_request` / `merge_hint` / `index_by_scope` (collect requests and reread hints for `reread_plan` and `check_upstream_changes`), and `superseded_validation` in `tests/test_context_packet.py` (superseded-receipt test fixture).
The cross-repository seam scanner (`engineer_context/seams.py`, `engineer-seams`,
`engineer-context seams`, MCP `seams`) was removed; its last source is at commit
`2021c5a0cd584cef6d2059859c77346cae656214` for any future reuse.

Librarian facts to respect when extending it: identity is `the-librarian`
0.3.0, it requires fresh `status` and returns exactly one JSON `TextContent`;
`search` is discovery only. Librarian exposes no project UID or generation
token, so configured business identity stays distinct from provider-asserted
identity. Assertions and contributions remain unavailable pending
`the_librarian#923h` and `the_librarian#rjr5`; do not invent those contracts.

The server program path in the configuration is absolutized lexically rather
than resolved, because dereferencing a virtual environment's entry point
changes the child's prefix. Corpus, reader and selection paths are fully
resolved. They are treated as paths only, so spaces are allowed and no launch
goes through a shell. The Librarian launch sends `--root` and, when selected,
`--manifest`; the current toolkit loads its reader from `tools.context_index`
under that root and rejects `--reader`, so `librarian.reader` and `setup
--librarian-reader` stay optional and exist only for a legacy release that
requires that argument.

Actual-provider verification is an opt-in owner run in `tests/integration/`
(outside default test discovery); it fails rather than skips when
`ENGINEER_LIBRARIAN_SOURCE` is absent. Fixtures are built only
through the owning Librarian `package.release_paths` plus `tools/initialize.py`
with non-identifying content; never point tests at a live project corpus or a
production index.

`scripts/verify-context-runtime.mjs` proves actual Pi discovery and a qualified
read with zero model requests. Pi SDK facts it depends on: passing `tools: []`
to `createAgentSession` is an empty allowlist that hides `codemode` and all
`mcp__*` tools; nested tool execution needs a last assistant message, which the
probe supplies through `SessionManager.inMemory` preloaded entries; MCP servers
connect in the background, so a direct `tool.execute` must poll
`session.getAllTools()` first; and MCP tools resolve to `CallToolResult`, so
content text must be parsed and `isError` surfaced. The MCP extension's default
configuration loader and log path read `getAgentDir()`
(`PI_CODING_AGENT_DIR` or `~/.pi/agent`) rather than the session's `agentDir`,
so the probe passes an explicit empty `loadConfig` and a private `logPath`;
otherwise operator-configured servers launch and a saved `component-context`
entry would shadow the registered provider. The receipt records
`configured_mcp_servers: 0` alongside `model_requests: 0` as that isolation
evidence.

## RTK bash output compression

- Toolchain: Apache-2.0 `rtk-oss` (`rtk-oss-x86_64-unknown-linux-musl.tar.gz`; version and SHA-256 in `scripts/toolchain.env`, no BUSL code) at `.local/tools/rtk-<version>/bin/rtk` (`RTK_BINARY` in `scripts/local_env.py`), installed and verified by `scripts/bootstrap-toolchains.sh`. Use only the `rtk-oss` assets.
- Environment (`base_environment()`): `rtk` on `PATH`, `RTK_TELEMETRY_DISABLED=1`, `RTK_DB_PATH=.local/environment/rtk/history.db`. `ENGINEER_DISABLE_RTK=1` turns the Pi rewrite off.
- Eval: `python3 scripts/eval_rtk_savings.py [--runs N] [--json] [--sessions-dir DIR] [--skip-path-part TEXT ...]` (tests: `scripts/test_eval_rtk_savings.py`) compares raw and rewritten commands on a synthetic repository for bytes, estimated tokens (`ceil(bytes/4)`), wall-clock overhead, exit codes and key facts, and with `--sessions-dir` counts the recorded Pi `bash` calls that `rtk rewrite` would compress (never executed; sensitive and corpus paths matching `DEFAULT_SKIPPED_PATH_PARTS`, `ENGINEER_RTK_SKIP_PATH_PARTS`, or `--skip-path-part` are skipped).
- Measured (pinned `rtk-oss`, 13 commands): 95,343 to 38,863 bytes (23,840 to 9,721 tokens), 59.2% saved (59.7% on the 11 RTK rewrites; `git status` 64.5%, `git log` 59.3%, `grep -rn` 78.2%, `pytest` 64-73%, `go test -v` 93-99%, dense `git diff` 0.8%, `python3 -m unittest` unfiltered); all exit codes and failure facts preserved; about 10 ms overhead. 49.1% of 2,663 recorded workspace `bash` calls (124 sessions) were eligible. Usage: `docs/advanced.md#bash-output-compression-rtk`.

## Build and test commands

- Toolchain bootstrap and submodule builds. `scripts/toolchain.env` is the one
  pin file (Go, Bun, `gh`, `jq`, `rtk-oss`, ruff: versions and SHA-256s). Bash
  sources it; `local_env.toolchain_pins()` parses it; `fetch_verified` in
  `bootstrap-toolchains.sh` is the one download-and-checksum helper. Bump a
  version and its checksum together. CI's `setup-bun` version must equal
  `BUN_VERSION` (`test_toolchain_pins.py` checks it). AgentsView builds with
  its own `AGENTSVIEW_BUN_VERSION`, from its `packageManager` field:
  ```sh
  bash scripts/bootstrap-toolchains.sh
  bash scripts/build.sh agentsview kata
  ```
- Service binaries come from kenn-io release archives. `scripts/service-releases.json`
  pins each service's version and archive SHA-256; a `null` pin builds that service
  from its submodule source with `build.sh`. Use `null` for a fork that carries a patch
  upstream has not released. `service_binaries.py` downloads each archive with parallel
  range requests, checks it and keeps the newest one in `.local/downloads/`:
  ```sh
  python3 scripts/service_binaries.py install kata roborev agentsview forge
  python3 scripts/service_binaries.py latest forge   # newest release and SHA-256
  ```
  `build.sh` fetches Go modules from the proxy only, with no `direct` git fallback.
- Shared `scripts/` helpers: `private_io.py` (0600 `write_exclusive` for create-only, `atomic_write` for same-directory replace or `replace=False` link, `git_would_track`) and `script_loader.load_script("tool-health.py")` for hyphenated scripts, loaded once and cached. Underscore modules (`local_env`, `preflight`, `private_io`) are plain imports. `local_env.agentsview_config_lock(path, command)` holds the AgentsView `config.toml.lock` for every config edit. `src/engineer_context/storage.py` keeps its own writer because the installed package cannot import `scripts/`.
- Engineer unit tests and lint: `dist/README.md` ("Maintainer checks"); CI (`.github/workflows/ci.yml`) runs them, including the context suite below.
- Task-bound evidence consumer (private venv with `engineer-task-context` installed):
  ```sh
  python -m unittest discover -s tests -p 'test_context_*.py'
  ENGINEER_LIBRARIAN_SOURCE=~/the_librarian PYTHONPATH=tests/integration python -m unittest test_context_real_providers
  ```
- Upgrades (`scripts/upgrade.py`; state in ignored `.local/upgrade/`):
  ```sh
  python3 scripts/upgrade.py status     # pins vs upstream/npm latest
  python3 scripts/upgrade.py run        # snapshot, apply, verify, cutover
  python3 scripts/upgrade.py rollback [SNAPSHOT]
  python3 scripts/upgrade.py drill      # rehearse a live rollback on current versions
  python3 scripts/upgrade.py discard    # remove the candidate worktree
  ```
  - `apply` creates the candidate worktree `.local/upgrade/tree` (submodules
    as worktrees of the live ones; `.local/tools` and `.local/cache` linked).
    It moves each service submodule to its latest release tag and pins that
    release, unless the submodule has commits the release lacks: that one stays
    put and becomes source-built. `--from-source NAME,...` instead moves NAME to
    upstream `origin/main`, replays any carried local commits (warns while
    unpublished) and source-builds it. It stages its gitlinks and bumps every tracked Pi and pi-subagents
    pin mention there (`--pi`/`--pi-subagents` `latest|keep|X.Y.Z`). The live
    checkout is not modified.
  - `verify` installs the release binaries, copies a source-built binary from the
    live checkout when its source is unchanged (builds it otherwise), checks each binary reports its source revision,
    runs the tree's Python and Bun suites and `smoke.py` (offset 3000) against
    the candidate Pi in `.local/upgrade/tree/.local/pi-<version>`, and only
    then records `.local/upgrade/candidate.json` (submodule revisions and pins).
  - `run` takes its snapshot only after `verify` passes, so a failed attempt
    leaves no snapshot behind.
  - `cutover` refuses a tree changed since verify, stops services, refreshes
    the snapshot's databases (SQLite backup API) and configs, moves the live
    submodules, pins and binaries to the candidate, installs Pi and
    extensions, restarts, and gates on `accept` plus running revisions; any
    failure restores binaries, sources, pins, Pi, data and configs, keeping
    the failed state as `pre-rollback-*`. Success removes the tree.
  - A failed `apply` or `verify` changes nothing live; fix and rerun, or
    `discard`.
  - Snapshots keep the newest 3. A database migrated by a newer service cannot
    be opened by the older one, so roll back from the pre-upgrade snapshot only.
- Librarian (owner install only, `~/the_librarian`):
  ```sh
  cargo test --manifest-path ~/the_librarian/Cargo.toml
  ```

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

The coder contract is `scripts/pi-coder-contract.md`; `setup` installs it as
the private `pi/AGENTS.md`.

`setup` without `--forge-binary` keeps the saved Forge binary (and so Pi's `kata` and
`kenn-forge` MCP entries); `--without-dev-tools` removes them, and the installer and
`scripts/upgrade.py` pass the matching flag. `accept` fails `dev-tools-config` when Forge
service markers exist but `environment.json` records no binary. After `gh pr create` the
Forge workspace extension (`pr-association.ts`) appends a `Forge PR association` note
(Verified or NOT verified, never a republish); recovery is in `docs/advanced.md#forge-pr-association`.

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
- `scripts/jira-intake.py`: manual one-ticket Jira XML export to approved Kata
  tasks (`init`, `check`, `record --apply`); contract in `context/jira-intake.md`.
- `local_env.py configure-librarian`: usage and `--audit` flags are in
  `docs/advanced.md` ("Optional: connect a Librarian instance"). It probes
  `librarian-mcp --help`, defaults to `the-librarian` on fresh installs, keeps
  existing `<instance>-librarian` bindings and reports unmanaged ones.
  `scripts/verify-forge-tools.mjs` starts its Pi client through
  `scripts/pi-headless.mjs` (`withPiSession`, `pollUntil`).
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
for standalone `pi` invocations), populates all 30 advertised USAi chat models
into `.local/environment/pi/models.json` (excluding embedding models
`cohere_english_v3`, `cohere-v4` and `text-embedding-005`), and supports opposite-family
adversarial pairing via `--review-model`:

- `defaultProvider`: `"usai"`
- Coder default (`usai.json.model` / `pi/settings.json.defaultModel`): `"claude-sonnet-5.6"`
- Forge coder launch targets (`forge/config.toml`): `key = "pi-sonnet"` (`Pi (Sonnet)`, the saved coder model), `key = "pi-argon"` (`Pi (Gemini 4 Argon)`, `"gemini-4-argon"`), and `key = "pi-jira-refinement"` (`Pi (Jira refinement)`, `"gemini-4-carbon"`). Builtin `pi`, `claude`, `codex`, `gemini`, `opencode` and `aider` are disabled; `LEGACY_FORGE_PI_KEY`/`LEGACY_FORGE_PI_LABEL` in `scripts/local_env.py` only drive `migrate_forge_agents()`, which `setup` and `configure-provider` run on an existing file. Each profile's `env` records `KENN_FORGE_TARGET_KEY`, `ENGINEER_MODEL`, `ENGINEER_MODEL_CONTEXT_WINDOW` and `ENGINEER_MODEL_MAX_TOKENS` from `resolve_model_limits()`; `pi_launch()` applies them up to the tracked limits
- Model limits: `usai-models.json` keeps `models` plus provider-advertised `model_limits`; `USAI_MODEL_LIMITS` caps Claude 5.x at 400k, older Claude and Gemini at 200k and GPT at 272k (32k output each; setup and `list-models` warn about models without a window); `resolve_model_limits()` combines them for `pi/models.json`, Forge `env` and Copilot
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
- Forge workspace execution lives in `scripts/pi-extensions/forge-workspace/` (installed by
  `install_forge_extension()`); read the module you change. It loads the workspace context,
  reports lifecycle to Forge's Pi hook, gates `gh pr merge`, enforces the review budget
  (`context/engineering-workflow.md`), runs repository lint before `git push`
  (`context/forge-lint.md`), appends a `Recovery:` line to failed tool results for recurring causes
  (`recoveryHint` in `recovery.ts`; Kata binding or daemon, `missing-path`, `edit-match`,
  `bad-arguments`, `git-identity`), compresses bash output with RTK and overrides the Superpowers
  planning and finishing skills. `scripts/test_drift.py` checks it against the pinned Superpowers.
  `local_env.py init-repo` installs a `pre-push` guard that rejects pushes of `main`/`master`.

## RTK bash output compression

- Toolchain: Apache-2.0 `rtk-oss` (`rtk-oss-x86_64-unknown-linux-musl.tar.gz`; version and SHA-256 in `scripts/toolchain.env`, no BUSL code) at `.local/tools/rtk-<version>/bin/rtk` (`RTK_BINARY` in `scripts/local_env.py`), installed and verified by `scripts/bootstrap-toolchains.sh`. Use only the `rtk-oss` assets.
- Environment (`base_environment()`): `rtk` on `PATH`, `RTK_TELEMETRY_DISABLED=1`, `RTK_DB_PATH=.local/environment/rtk/history.db`. `ENGINEER_DISABLE_RTK=1` turns the Pi rewrite off.
- Measurements and usage: `docs/advanced.md#bash-output-compression-rtk`.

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
- Shared `scripts/` helpers: `private_io.py` (0600 `write_exclusive` for create-only, `atomic_write` for same-directory replace or `replace=False` link, `git_would_track`) and `script_loader.load_script("tool-health.py")` for hyphenated scripts, loaded once and cached. Underscore modules (`local_env`, `preflight`, `private_io`) are plain imports. `local_env.agentsview_config_lock(path, command)` holds the AgentsView `config.toml.lock` for every config edit.
- Engineer unit tests and lint: `dist/README.md` ("Maintainer checks"); CI (`.github/workflows/ci.yml`) runs them.
- Upgrades (`scripts/upgrade.py`; one backup in ignored `.local/upgrade/backup`):
  ```sh
  python3 scripts/upgrade.py status          # pinned vs latest releases, Pi and pi-subagents
  python3 scripts/upgrade.py run [NAME...]   # update to the latest releases and Pi
  python3 scripts/upgrade.py rollback        # restore the last run's backup
  ```
  `run` checks each release SHA-256 before any change, stops the services, backs up
  the binaries, databases, gitlinks and pin files, swaps the binaries, moves each
  submodule to its release tag, installs Pi and extensions, migrates Kata, and
  restarts. If `accept` or a version check fails, it restores the backup. It runs
  no test suites. CI tests Engineer's code, and the release checksum covers the
  binaries. A source-built (`null`) service is left alone. Commit the changed pins
  and gitlinks afterwards.

### Owner diagnostics (run only when asked or when the named subsystem fails)

- `python3 scripts/tool-health.py [--cwd DIR] [--project NAME]`: read-only check
  of Kata daemon reachability, the directory's Kata project binding and
  Librarian index freshness; prints a `fix:` line per failure (exit 1). Run it
  when a `kata` or Librarian MCP call fails before retrying.
- `python3 scripts/local_env.py status` (service health) and `accept [--repo PATH ...]` (whole-host PASS/FAIL; needs a login shell for `systemctl --user`).
- `verify-pi-policy [--cwd PATH]` checks the policy coder and review Pi load (`context/engineering-workflow.md#loaded-policy-by-surface`); `scripts/verify-forge-tools.mjs PI_EXECUTABLE AGENT_DIR` proves a fresh Pi client can call the Kata and Forge target tools.
- `python3 scripts/local_env.py verify-handoff WORKSPACE_ID [--commit SHA]` joins a Forge Kata workspace's task, Pi, AgentsView and roborev linkage by Kata issue UID, worktree, branch, session and commit; Kata workspaces show reviews through the roborev hook (`GAP native-review-ui`).
- `smoke.py` starts isolated loopback services and checks every shifted port.

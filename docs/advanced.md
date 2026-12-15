# Engineer: advanced and maintainer reference

The [README](../README.md) covers everyday installation and use through
`./engineer`. This guide covers lower-level `scripts/local_env.py` commands,
corporate proxy setup, manual Jira intake, optional Librarian bindings, and
maintainer operations. Pinned versions: Pi is `PI_VERSION` in
`scripts/local_env.py`; Go, Bun, `gh`, `jq`, RTK and ruff are in
`scripts/toolchain.env`.

## Contents

- [Services and ports](#services-and-ports)
- [TLS-inspecting corporate proxies](#tls-inspecting-corporate-proxies)
- [Initialize a Git repository](#initialize-a-git-repository)
- [USAi key rotation and model selection](#usai-key-rotation-and-model-selection)
- [Daily CLI workflows](#daily-cli-workflows)
- [Manual Jira-to-Kata intake](#manual-jira-to-kata-intake)
- [Demo screenshots and PR evidence](#demo-screenshots-and-pr-evidence)
- [Optional: connect a Librarian instance](#optional-connect-a-librarian-instance)
- [Optional: task-bound business evidence and seams](#optional-task-bound-business-evidence-and-seams)
- [Host checks and diagnostics](#host-checks-and-diagnostics)
- [Forge PR association](#forge-pr-association)
- [Bash output compression (RTK)](#bash-output-compression-rtk)
- [Configuration reference](#configuration-reference)
- [Maintenance](#maintenance)

## Services and ports

| Service | Local URL | Systemd user unit |
| --- | --- | --- |
| **Forge** | http://127.0.0.1:18091/ (MCP `:18092/mcp`) | `engineer-forge.service` |
| **Kata** | http://127.0.0.1:17777/kata | `engineer-kata.service` |
| **roborev** | http://127.0.0.1:17374/reviews (API `:17373`) | `engineer-roborev.service` |
| **AgentsView** | http://127.0.0.1:18080/ | `engineer-agentsview.service` |

Every service binds to `127.0.0.1`. Set `ENGINEER_PORT_OFFSET` (for example
`1000`) to shift all ports at once; see
[try-in-a-second-wsl-distro.md](try-in-a-second-wsl-distro.md#ports-are-shared-with-your-other-distros).

## TLS-inspecting corporate proxies

Networks that re-sign HTTPS traffic with a private root CA (such as Zscaler)
break tools that ignore Ubuntu's system trust store (`pip`, `npm`, Node `fetch`,
`httpx`, and `requests`). Engineer forwards CA and proxy settings to Forge, Pi,
and the background services automatically:

- **Default CA bundle:** When `/etc/ssl/certs/ca-certificates.crt` exists and no
  custom CA variable is set, Engineer points `SSL_CERT_FILE`,
  `REQUESTS_CA_BUNDLE`, `PIP_CERT`, and `NODE_EXTRA_CA_CERTS` to it. Install
  your organization's root certificate into `/usr/local/share/ca-certificates/`,
  run `sudo update-ca-certificates`, and agents pick it up with no extra config.
- **Custom variables:** Engineer passes through `SSL_CERT_FILE`, `SSL_CERT_DIR`,
  `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `PIP_CERT`, `NODE_EXTRA_CA_CERTS`,
  `AWS_CA_BUNDLE`, `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `ALL_PROXY` (upper
  and lower case), and Node CA flags in `NODE_OPTIONS`. Loopback (`127.0.0.1`,
  `localhost`) is always appended to `NO_PROXY` when a proxy is set.
- **Applying custom variables to services:** Import custom environment variables
  into your user service manager (`systemctl --user import-environment VAR ...`
  or `~/.config/environment.d/*.conf`), re-run `install-roborev-service` if
  needed, and restart the services when no live Forge workspaces are running.

## Initialize a Git repository

`./engineer add-repo ~/some_repo` wraps `init-repo` and `accept --repo`. Ensure
the four services are running (`python3 scripts/local_env.py status`) and GitHub
is signed in (`./scripts/gh-local.py auth status`), then run:

```bash
python3 scripts/local_env.py init-repo ~/some_repo [--project NAME] [--skip-kata]
python3 scripts/local_env.py accept --repo ~/some_repo
```

`init-repo` is idempotent and never overwrites existing files:

1. Verifies that the path is a non-bare Git checkout.
2. Registers the checkout in Forge.
3. Installs roborev commit hooks (`roborev init --no-daemon`) and writes
   `.roborev.toml` from `scripts/templates/roborev.toml` if absent.
4. Initializes `.kata.toml` (`kata init --project NAME`, defaulting to the
   directory name) unless `--skip-kata` is passed, and checks that Forge maps
   the Kata project to the repository. Commit `.kata.toml` and `.roborev.toml`
   through a feature branch and pull request, never directly on `main`.
5. Installs a `pre-push` guard in the repository's shared hooks directory that
   blocks pushes or deletions of `main` / `master` unless a human types `yes` at
   an interactive terminal (remove with `--remove-guard`).

Because `git push --no-verify` can bypass a local hook, enable GitHub branch
protection on `main` as the server-side backstop:

```bash
./scripts/gh-local.py api -X PUT repos/OWNER/REPO/branches/main/protection \
  --input - <<'JSON'
{"required_status_checks": null, "enforce_admins": true,
 "required_pull_request_reviews": {"required_approving_review_count": 1},
 "restrictions": null, "allow_force_pushes": false, "allow_deletions": false}
JSON
```

## USAi key rotation and model selection

### Key storage and rotation

- `set-key` (wrapped by `./engineer key`) reads your key from a hidden terminal
  prompt or `stdin` and refuses keys passed as CLI arguments.
- The key lives only in `.local/environment/secrets/usai-api-key` (`0600`).
  `pi/models.json` invokes `scripts/usai-key.py` per model request, so the key
  never enters environment variables or config files (`--private-only` skips
  updating `~/.pi/agent/`).

To rotate an expired or revoked key (for example after an HTTP `401`):

```sh
python3 scripts/local_env.py set-key
python3 scripts/local_env.py list-models --base-url https://api.gsa.usai.gov/api/v1
```

New Forge sessions and roborev jobs pick up the new key immediately without a
service restart. Restart any Pi or Copilot sessions that were already open.

### Changing coding and review models

`./engineer models` wraps the two lower-level commands below:

1. **Refresh catalog:** `python3 scripts/local_env.py list-models --base-url https://api.gsa.usai.gov/api/v1`
   fetches `/models` into `usai-models.json`.
2. **Configure models:**
   `python3 scripts/local_env.py configure-provider --base-url <url> --model <coder> --review-model <reviewer> --api openai-completions`
   writes chat models to `pi/models.json`, updates `pi/settings.json`,
   `usai.json`, Forge launchers, Copilot limits, and `roborev/config.toml`, then
   restart roborev with `systemctl --user restart engineer-roborev.service`.

Model rules enforced by `configure-provider`:

- **Cross-family review:** When `--review-model` is set, the coder and reviewer
  must belong to different model families (Claude, OpenAI, or Gemini). Always
  pass `--review-model` when changing `--model` if you want to preserve
  cross-family review; omitting `--review-model` clears any saved reviewer
  pairing from `usai.json` and `roborev/config.toml`.
- **Context caps (`resolve_model_limits`):** Main Claude and Gemini models cap
  at 400k context, GPT Sol at 272k, and `gemini-4-argon` at 200k (each with 32k
  max output), combined with the smaller of any provider-advertised limits in
  `usai-models.json` so Pi compacts before hitting stream cutoffs.
- **Allowed direct launches:** `scripts/pi-local.py --model` accepts the
  configured coder model, reviewer model, or `gemini-4-argon`.

## Daily CLI workflows

```sh
python3 scripts/terminal-local.py open pi        # open/attach a persistent tmux shell, then run ./engineer pi inside it
python3 scripts/terminal-local.py open copilot   # open/attach a persistent tmux shell, then run ./engineer copilot inside it (plain `copilot` uses ~/.copilot)
kata ready --no-label blocked --no-label deferred --agent && kata claim <id>
roborev review --repo "$PWD" --branch --wait --min-severity medium
```

Each delivery uses at most one whole-branch review and one focused fix pass; see
`context/engineering-workflow.md#bounded-delivery-review-and-dispositions`.

In Forge, create a workspace from a Kata task and launch **Pi (Sonnet)** or
**Pi (Gemini 4 Argon)**. The Forge workspace extension pushes the branch, opens
the pull request, links the PR and Kata task in Forge, and updates Kata
`work.attention` automatically (`ok` while running; `needs-human` if the session
exits without an explicit handoff).

## Manual Jira-to-Kata intake

`scripts/jira-intake.py` converts a single-issue Jira XML export into
human-approved Kata tasks (full contract in `context/jira-intake.md`):

```sh
# 1. Store the XML export privately (.local/jira-intake/<KEY>/, mode 0600)
scripts/jira-intake.py init ~/Downloads/JIRA-123.xml --access-path "owner-supplied XML export"

# 2. Edit refinements, assumptions, questions, and task definitions
$EDITOR .local/jira-intake/JIRA-123/intake.toml

# 3. Validate, preview commands, and create tasks
scripts/jira-intake.py check  .local/jira-intake/JIRA-123/intake.toml
scripts/jira-intake.py record .local/jira-intake/JIRA-123/intake.toml
scripts/jira-intake.py record .local/jira-intake/JIRA-123/intake.toml --apply
```

Each task records the ticket key, URL, XML SHA-256, original acceptance
criteria, approved refinements, and `jira.*` metadata (set `adopt = "<project>#<id>"`
to attach metadata to an existing task instead of creating a new one).

## Demo screenshots and PR evidence

`scripts/demo-capture.py` generates synthetic proof bundles under `.local/demos/`
and posts them to pull requests so reviewers can inspect behavior directly
(details in `context/demo-capture.md`):

```sh
python3 scripts/demo-capture.py doctor          # verify Node, Playwright, and Chromium
python3 scripts/demo-capture.py classify        # report change type (ui/api/backend/docs) + required evidence
python3 scripts/demo-capture.py capture --walkthrough --task the_engineer#86ey \
  --demonstrates "What changed" --url http://127.0.0.1:8000/ --step 'click:#save'
python3 scripts/demo-capture.py evidence --data in.json --command 'python3 calc.py' \
  --before origin/main --task the_engineer#86ey --demonstrates "Before/after output"
python3 scripts/demo-capture.py publish .local/demos/<task>/<bundle> --pr 42
```

Use synthetic inputs only and inspect every frame and output before running
`publish`.

## Optional: connect a Librarian instance

Engineer installs and operates without [The Librarian](https://github.com/GSA/the_librarian).
To bind a local Librarian instance so Pi (and optionally Copilot) can query
reviewed business context over MCP:

```sh
python3 scripts/local_env.py configure-librarian --librarian-root /abs/path/to/librarian-instance \
  [--librarian-mcp-name NAME] [--audit] \
  [--copilot-config .local/environment/copilot/mcp-config.json]
```

- Pass `--copilot-config .local/environment/copilot/mcp-config.json` to bind
  Engineer's isolated `./engineer copilot` profile (`COPILOT_HOME`), or pass
  `~/.copilot/mcp-config.json` to opt in a standalone personal Copilot profile.
- `--audit` enables full-text MCP access logging (`--audit-log --agent-label`)
  into `<librarian-root>/.local/audit/<label>-mcp-access.jsonl` (`pi-forge` for
  Pi/Forge, `copilot` when `--copilot-config` is passed). Restart Pi and Copilot
  afterward so new `librarian-mcp` processes pick up the flags, and verify with
  `node scripts/verify-audit-binding.mjs`.
- `python3 scripts/decision-trail.py` assembles a read-only retrospective in
  `.local/decision-trail/NAME.md` linking the approved ticket, Librarian audit
  hashes/locators, Kata task, Forge workspace, commit reviews, and PR decision
  without copying corpus prose. Its roborev and Forge URLs follow
  `ENGINEER_PORT_OFFSET`; `--roborev-url` and `--forge-url` override them.

## Optional: task-bound business evidence and seams

`engineer-context` (installed in a dedicated venv via
`python3 -m venv .local/context-venv && .local/context-venv/bin/pip install -e '.[test]'`)
provides read-only evidence collection from a bound Librarian plus the
stdlib-only cross-repository `seams` scanner.

Create a private (`0700`) working directory — packets can hold restricted
source text, and `engineer-context` refuses to write into group- or
world-accessible directories — with a binding config and request file:

**`.local/task-context/binding.json`:**

```json
{"schema": "engineer.context-config/v2",
 "librarian": {"project_id": "<project>", "executable": "<librarian-mcp>",
               "root": "<instance-root>", "reader": null, "selection": null}}
```

**`.local/task-context/request.json`:**

```json
{"task": {"daemon_id": "...", "project_uid": "...", "issue_uid": "...", "workspace_id": "..."},
 "business": [{"locator": "documents/guide.md#overview", "required": true}]}
```

```sh
install -d -m 0700 .local/task-context
engineer-context collect --config .local/task-context/binding.json \
  --request .local/task-context/request.json --output .local/task-context/packet.json
engineer-context report --packet .local/task-context/packet.json
engineer-context revalidate --config .local/task-context/binding.json \
  --packet .local/task-context/packet.json --task .local/task-context/task.json \
  --output .local/task-context/recheck.json
engineer-context seams --workspace-root ~/src --format markdown --max-chars 4000
engineer-context-mcp --config .local/task-context/binding.json   # stdio MCP server
```

`seams` scans local checkouts for UI-to-API routes, CDK-to-Lambda handlers,
async queue/stream wiring, and CloudFormation cross-stack imports, emitting
compact `file:line` citations with zero project-specific hardcoding.

Scans are bounded. Defaults: 20000 files, 1 MiB per file (larger files are
skipped), 64 MiB read in total, and 30 seconds. Override them with
`--max-files`, `--max-file-bytes`, `--max-total-bytes` and `--max-seconds`.
When a budget stops the scan, the output says so (`scan truncated:` line, or
`scan_truncated` in JSON). The MCP `seams` tool runs in a worker thread and
uses the configured `limits.timeout_seconds` as its time budget.

## Host checks and diagnostics

- `python3 scripts/local_env.py accept [--repo PATH]...` — read-only check of
  pins, binaries, submodules, CLI links, MCP servers, user services, USAi
  provider, key/GitHub presence, and repo hooks (wrapped by `./engineer doctor`).
- `python3 scripts/local_env.py verify-pi-policy [--cwd PATH]` — verifies that
  coder Pi and roborev review Pi keep separate policies and match
  `scripts/pi-coder-contract.md`.
- `python3 scripts/local_env.py verify-handoff WORKSPACE_ID [--commit SHA]` —
  verifies a Forge Kata workspace end to end across Forge, AgentsView, and
  roborev.
- `node scripts/verify-forge-tools.mjs PI_EXECUTABLE AGENT_DIR` — starts one
  fresh Pi client on `AGENT_DIR/mcp.json` and lists the Kata and Forge MCP tools
  it can call (no model request). Exit 1 names each missing tool.
- `python3 scripts/tool-health.py` — checks Kata reachability, `.kata.toml`
  binding, and Librarian index freshness.
- `python3 scripts/tool-failures.py --pi DIR --copilot DIR` — summarizes the
  most common failed tool calls across session logs (`context/tool-failures.md`).

## Forge PR association

Forge links the PR of a workspace branch to the workspace by itself. Pi needs
the `kata` and `kenn-forge` MCP tools to register or read back anything else.
After `gh pr create` in a Forge workspace, Pi reads the workspace targets from
Forge and adds a `Forge PR association` note to the result: `Verified` with the
link source, or `NOT verified`. An unverified link does not trigger a second
push or `gh pr create`. The agent reports the PR URL and that the workspace link
is unverified.

If the note says the Forge target tools are not available, Pi's `mcp.json` has
lost the `kata` and `kenn-forge` entries (for example after a `setup` rerun
that named no Forge binary on an older checkout). Recover in this order:

1. `python3 scripts/local_env.py accept`. A `FAIL dev-tools-config` line means
   `environment.json` records no Forge binary although the Forge service is
   installed. A `FAIL mcp` line means an entry is missing or not connected.
2. `python3 scripts/local_env.py setup --forge-binary <checkout>/forge/kenn-forge`
   (add your usual Librarian flags). It restores only the missing `kata` and
   `kenn-forge` entries at the saved port offset and keeps every other server.
   A rerun with no `--forge-binary` keeps the saved binary; `--without-dev-tools`
   is the only way to remove them (it records the choice, so `accept` does not
   flag it as drift).
3. Restart Pi, then run `node scripts/verify-forge-tools.mjs
   <pi_executable from .local/environment/environment.json>
   .local/environment/pi`. It must print an empty `missing` list.

An existing PR the workspace does not list is registered with
`kenn_forge_add_workspace_target` and read back with
`kenn_forge_list_workspace_targets`. Do not recreate closed PRs or workspaces.

## Bash output compression (RTK)

Engineer installs Apache-2.0 **`rtk-oss`** (`RTK_VERSION` in
`scripts/toolchain.env`, SHA-256 verified, no BUSL components) at
`.local/tools/rtk-<version>/bin/rtk` with `RTK_TELEMETRY_DISABLED=1`
and private state in `.local/environment/rtk/history.db`.

In Forge workspaces, `scripts/pi-extensions/forge-workspace/rtk.ts` rewrites
supported Pi `bash` calls (`git`, `grep`, `ls`, `pytest`, `go test`, etc.)
*after* publication and review-budget gates inspect the original command. On the
13-command synthetic benchmark (`python3 scripts/eval_rtk_savings.py`), RTK
reduces output bytes by **59.2%** while preserving every exit code and failing
assertion (`rtk recall <id>` retrieves omitted lines; set
`ENGINEER_DISABLE_RTK=1` to bypass).

## Configuration reference

All runtime state lives in gitignored `.local/environment/` (`0700`/`0600`;
override with `ENGINEER_RUNTIME_ROOT`):

| Path | Purpose |
| --- | --- |
| `environment.json` | Saved binary paths, Pi version pin, optional Librarian binding, and optional `port_offset` |
| `secrets/usai-api-key` | Owner-only (`0600`) USAi API key — the only file that stores the key |
| `usai.json` / `usai-models.json` | Selected coder/reviewer models and last fetched USAi `/models` catalog |
| `pi/models.json` | Pi `usai` provider calling `scripts/usai-key.py` per request |
| `pi/settings.json` / `pi/mcp.json` | Pi defaults, Superpowers, `pi-subagents`, and `kata`/`kenn-forge`/Librarian MCP bindings |
| `pi/extensions/forge-workspace/` | Forge workspace hooks, publication/review gates, and RTK output compression |
| `forge/config.toml` | Forge ports, MCP, and `pi-sonnet` / `pi-argon` agent launchers |
| `roborev/config.toml` | roborev daemon address and reviewer model (linked from `~/.roborev`) |
| `kata/config.toml` | Kata daemon listen address |
| `agentsview/config.toml` | AgentsView archive policy and session source directories |
| `gh/` | Isolated GitHub CLI credentials used by Forge and `scripts/gh-local.py` |
| `systemd/` | Generated user `systemd` service units |

## Maintenance

- **Preflight before PRs:** `./engineer preflight` (or
  `python3 scripts/workflow-gates.py preflight`) verifies branch state, push
  guards, temporary plan cleanup, PR evidence, roborev coverage, and Kata/Forge
  links with no model calls.
- **Test suites:** run the maintainer checks in
  [dist/README.md](../dist/README.md#maintainer-checks).
- **Smoke test:** stop services, run
  `python3 scripts/smoke.py --forge-binary forge/kenn-forge` (or set
  `ENGINEER_PORT_OFFSET=3000` to run alongside live services), then restart.
- **Toolchain upgrades:** `python3 scripts/upgrade.py status` checks upstream
  drift; `upgrade.py run` snapshots state, builds and tests in an isolated
  worktree, switches services over with automatic rollback on failure, and
  supports manual `upgrade.py rollback` and `upgrade.py drill`.

More detail: [context/project.md](../context/project.md),
[context/tools.md](../context/tools.md),
[context/status.md](../context/status.md), and
[context/system-architecture.md](../context/system-architecture.md).

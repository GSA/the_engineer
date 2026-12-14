# Current status

## Scope

The 1.0 scope is Engineer (`GSA/the_engineer`, Ubuntu 26.04 LTS, Python `>=3.14`)
alongside optional Librarian (`GSA/the_librarian`), with Engineer's stdlib-only
cross-repository seam scanner (`engineer-context seams`) for code that crosses
repository boundaries. Knowitall is archived. Librarian and its corpus are
owner-only and optional today: teammate installs have neither, and every
Engineer code path works without them. Librarian becomes a remote MCP server
with its own installer under `the_librarian#a4ra`; hosting is planned in `jmga`.

## Current priorities (`the_engineer`)

Forge's `pi-jira-intake` profile records agent-attributed Katas. Audit them
by Jira key at Ready for Test; see `context/jira-intake.md`.

List live work with `kata list --agent` or
`kata ready --no-label blocked --no-label deferred --agent`.

### 1.0 release completion

- `y2a9` (P2, `1.0`): supported host and Python floor set to Ubuntu 26.04 LTS
  and Python `>=3.14` across `pyproject.toml`, CI, `dist/` and documentation.
- `h1j3` (P1, `1.0`): GSA CC0-1.0 `LICENSE.md` and `CONTRIBUTING.md`.
- `4fqt` (P2, `1.0`): `context/status.md` and `context/project.md` refreshed to
  current 1.0 state.
- `8dhk` (P1, `1.0`): `local_env.py` `accept` MCP probe runs in `RUNTIME_ROOT`
  so `doctor` and `upgrade.py drill` succeed outside bound directories.
- `evfb` (P1, `1.0`): 1.0 readiness checklist (`docs/release/1.0-readiness.md`)
  with command, test and commit evidence.
- `6cpv` (P1, `1.0`): 1.0 release notes (`docs/release/v1.0.0-release-notes.md`)
  drafted with `gemini-4-argon` (`pi-argon`) and reviewed by the owner; package
  and MCP server versions bumped to `1.0.0` for the `v1.0.0` tag.
- `46ms` (P3): Windows desktop shortcuts on WSL (`./engineer install` creates
  them, `uninstall` removes them); the shortcut script is shared with Pocket
  Engineer (`windows/shortcuts.ps1`, pinned in `windows/shortcuts.source`).

### Post-1.0 backlog (`post-1.0`)

- `430a` (P2): upstream Forge support for explicit, evidence-backed Kata closure
  after a confirmed PR merge. The owner-review proposal is
  `docs/upstream/forge-kata-closure-proposal.md`. The owner set the gate: PR
  merge and a closed workspace. Nothing is implemented or filed upstream until
  the owner answers the remaining open questions.
- `8s8d` (P3): extract `engineer_context/seams.py` to `the_explorer`. The
  Medallion boundary docs are shipped. Once `the_explorer#p0yt` lands, mark the
  `seams` CLI/MCP surface an archived shim for one release, then remove it. Any Explorer
  binding stays optional, like Librarian.
- `64mb` (P3, blocked, deferred): host Forge, Kata and roborev on an always-on
  machine with stable networking.
- `jmga` (P3, deferred): plan approved private hosting for Engineer and a
  hardened Librarian.
- `vg0b` (P3, deferred): complete OneDrive cloud copy and running-application
  restore checks.

## Live environment (owner install)

- Host: Ubuntu 26.04.1 LTS (`x86_64`), Python `3.14.4`. Checkout `~/engineer`,
  `unit_prefix = "engineer"`. It has no `.local/engineer-install.json`, so
  manage it with `scripts/local_env.py` (`./engineer install`/`uninstall`
  refuse it).
- Units `engineer-{kata,roborev,agentsview,forge}.service` on loopback:
  Kata `v0.26.0-2-gaea21117`, roborev `v0.78.0-1-g4d51f9cc`,
  AgentsView `v0.50.0-89-g39cd4083d`, Forge `v0.11.0`, Pi `1.8.0`
  (`pi-subagents` `0.90.0`), `rtk-oss` `1.3.0`. Details in `context/tools.md`,
  URLs in `README.md`.
- Registered Forge repositories: `gsa/the_engineer` (`~/engineer`) and
  `gsa/the_librarian` (`~/the_librarian`). Forge Kata mappings:
  `gsa/the_engineer` -> `the_engineer`, `gsa/the_librarian` -> `the_librarian`,
  `biggestbinary/helix-mirror` -> `helix-mirror`.
- Models (`usai.json`, `pi/settings.json`, `roborev/config.toml`): coder
  `claude-sonnet-5.5`, reviewer `gpt-6.1-sol-latest-guardrails-defaultv2`,
  Forge targets `pi-sonnet` (`Pi (Sonnet)`) and `pi-argon` (`gemini-4-argon`).
  `pi/models.json` holds 26 USAi chat models; `USAI_MODEL_LIMITS` caps Claude
  5.x at 400k context, GPT Sol at 272k and `gemini-4-argon` at 200k, each with
  32k output, combined with provider-advertised limits by `resolve_model_limits()`.

## Bash output compression

RTK (`rtk-oss` 1.3.0, Apache-2.0) compresses Pi `bash` output through the Forge
workspace extension after the publication and review-budget gates; the
measured savings (59.2% fewer bytes on the synthetic eval, exit codes and
failure facts preserved) are in `context/tools.md#rtk-bash-output-compression`.

## Standing gates

- Kata closure is manual: `kata close` only after acceptance is met, with PR,
  commit or test evidence. Forge's Kata integration is read-only; `430a` tracks
  explicit closure once a PR is merged and its workspace is closed.
- GitHub branch protection is enabled on `main` for `GSA/the_engineer` and
  `GSA/the_librarian` (`required_pull_request_reviews`, `enforce_admins`, no
  force-pushes or deletions, per `kt2r`), backed locally by the `pre-push`
  guard and the Pi publication gate.
- Librarian audit logging (`configure-librarian --audit`) activates on the
  owner install after reinstalling the `librarian-mcp` adapter from
  `~/the_librarian/tools/context-mcp`, rerunning `configure-librarian --audit`
  and restarting clients.

## Where things are documented

| Topic | Location |
| --- | --- |
| Product, boundaries, where knowledge lives | `context/project.md` |
| Services, versions, CLIs, configuration | `context/tools.md` |
| Workflow, review budget, PR evidence | `context/engineering-workflow.md` |
| Runtime topology | `context/system-architecture.md` |
| Jira intake, demo capture, tool failures | `context/jira-intake.md`, `context/demo-capture.md`, `context/tool-failures.md` |
| Teammate and installer usage | `README.md`, `docs/advanced.md`, `dist/README.md` |

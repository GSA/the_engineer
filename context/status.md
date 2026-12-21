# Current status

## Scope

The 1.0 scope is Engineer (`GSA/the_engineer`, Ubuntu 26.04 LTS, Python `>=3.14`)
alongside optional Librarian (`GSA/the_librarian`), with Engineer's stdlib-only
cross-repository seam scanner (`engineer-context seams`) for code that crosses
repository boundaries. Knowitall is archived. Librarian is owner-only and
optional (`context/project.md`).

## Current priorities (`the_engineer`)

Forge's `pi-jira-intake` profile records agent-attributed Katas. Audit them
by Jira key at Ready for Test; see `context/jira-intake.md`.

List live work with `kata list --agent` or
`kata ready --no-label blocked --no-label deferred --agent`.

### 1.0 release

The 1.0 items (`y2a9`, `h1j3`, `4fqt`, `8dhk`, `evfb`, `6cpv`) are recorded with
evidence in `docs/release/1.0-readiness.md`. `46ms` (P3) added Windows desktop
shortcuts on WSL (see `README.md`, "Windows desktop shortcuts").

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
- Services, pinned versions, ports and models: `context/tools.md` (URLs in
  `README.md`). Pi `1.10.0` runs with `pi-subagents` `0.91.0`.
- Registered Forge repositories: `gsa/the_engineer` (`~/engineer`) and
  `gsa/the_librarian` (`~/the_librarian`). Forge Kata mappings:
  `gsa/the_engineer` -> `the_engineer`, `gsa/the_librarian` -> `the_librarian`,
  `biggestbinary/helix-mirror` -> `helix-mirror`.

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

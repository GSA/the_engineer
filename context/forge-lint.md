# Forge lint before publication

Forge agents run each repository's CI lint, format-check and static-analysis
commands before pushing or creating/updating a PR. They use the repository's
pinned tools and CI scope. They rerun checks after code changes, merge conflict
resolution and review fixes. Tests and Engineer preflight are separate checks.
Agents record commands and results in the PR or Kata.

## Push guard

The Pi Forge extension checks every repository targeted by a bash `git push`.
It runs checks from that repository's root, including pushes through `git -C`,
`cd`, wrappers and nested shells. Each check has a 120-second timeout.
Failures, missing tools, invalid configuration and timeouts block the push.
The tool result shows the command and bounded error output. The guard runs
checks again on every push; it does not cache passing results.

Set exact checks in a tracked `.engineer-lint.json` at the repository root:

```json
{
  "commands": [
    [".venv/bin/ruff", "check", "."],
    [".venv/bin/ruff", "format", "--check", "."]
  ]
}
```

Each entry is a program followed by its arguments. Commands run without a
shell. Use a repository check script for compound commands. Set commands to
match CI, use check-only modes, and keep secrets out of configuration.
Explicit commands replace automatic detection. This also lets Go repositories
select their CI tool and version, such as `golangci-lint run ./...`, rather
than using the fallback tool.

Without explicit configuration, the guard runs all detected checks:

- Ruff configuration (`ruff.toml`, `.ruff.toml`, or `[tool.ruff]` in
  `pyproject.toml`): `ruff check --no-cache`. It prefers `.venv/bin/ruff`.
- A Go module with `.golangci.yml`, `.golangci.yaml`, `.golangci.toml` or
  `.golangci.json`: `golangci-lint run ./...`.
- A Go module without that configuration: `golint -set_exit_status ./...`.
  Golint is a legacy tool. Set explicit commands when CI uses a different tool.
- A root `package.json` with a `lint` script: `<manager> run lint`.
  The manager comes from `packageManager`, then a pnpm, Yarn or Bun lockfile,
  then npm. Install the pinned manager and dependencies before pushing.

Detection is a fallback, not a CI workflow interpreter. Agents read CI and
repository instructions for extra checks, nested projects and custom commands.
Repositories without detected checks still follow the agent lint requirement.
The runtime guard covers pushes; the prompt carries the PR create/update rule.

## Blockers and handoff

Agents fix lint failures and tool setup before ready-for-review publication.
They report unresolved blockers to the owner. A draft PR is a handoff, not
passing lint evidence. A blocked push needs an operator decision before that
handoff can proceed. The operator can set `ENGINEER_DISABLE_LINT_GATE=1` for an
explicit exception. Agents keep the guard enabled. The former Ruff-only bypass
is replaced by this flag.

## Install

`python3 scripts/local_env.py setup` installs the shared coder contract and
Forge extension. To refresh only existing installed policy files, copy
`scripts/pi-coder-contract.md` to `.local/environment/pi/AGENTS.md` with mode
0600 and run `local_env.install_forge_extension()` from Python with `scripts`
on its import path. Reload active Pi sessions with `/reload`; new sessions
load the updated files automatically.

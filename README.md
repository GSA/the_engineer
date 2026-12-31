# Engineer

Engineer sets up a private AI coding workstation on Ubuntu (WSL2 on Windows, or
an AWS WorkSpace). It connects terminal coding agents to GSA's **USAi** models
and adds local web dashboards to manage tasks, review every change with a
second AI model, and track usage.

| Component | Role |
| --- | --- |
| **Pi** | Terminal coding agent powered by USAi |
| **GitHub Copilot CLI** (optional) | GitHub's terminal agent running on USAi (no Copilot license required) |
| **Forge** (developer tools) | Web console: launch isolated Git workspaces for tasks and review pull requests |
| **Kata** (developer tools) | Shared local task tracker for you and your agents |
| **roborev** (developer tools) | Continuous background code review using a second model family |
| **AgentsView** | Searchable archive and usage dashboard across your AI sessions |
| **Superpowers** | Built-in agent skills that enforce planning, testing, and verification |

Every service runs on your computer and listens only on `127.0.0.1` (loopback).
Your USAi API key stays in one owner-only file (`0600`). Engineer never writes
the key to Git, logs, settings files, or environment variables, so commands
that an agent runs do not inherit it.

> **On Windows and only want an AI assistant?**
> [Pocket Engineer](https://github.com/GSA/pocket-engineer) is a one-double-click
> Windows installer for Copilot CLI, Pi, and the usage dashboard on USAi.

## What it looks like

Engineer builds and wires upstream open-source tools on your machine:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kenn-io/forge/docs-assets/maintainer-overview-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/kenn-io/forge/docs-assets/maintainer-overview-light.svg">
  <img src="https://raw.githubusercontent.com/kenn-io/forge/docs-assets/maintainer-overview-light.svg" alt="Forge dashboard showing a pull request beside its live coding-agent workspace">
</picture>

*Forge keeps each pull request and task beside its isolated Git worktree and live agent terminal.*

<p align="center">
  <img src="https://raw.githubusercontent.com/kenn-io/roborev/docs-generated-assets/web-ui.png" alt="roborev browser UI showing commit review queue and structured findings" width="49%">
  <img src="https://raw.githubusercontent.com/kenn-io/agentsview/docs-generated-assets/screenshots/dashboard.png" alt="AgentsView analytics dashboard showing session activity and token usage" width="49%">
</p>

*Left: **roborev** reviews commits in the background with a second model family. Right: **AgentsView** archives transcripts and tracks token usage locally.*

## Requirements

- Ubuntu 26.04 LTS or newer (`x86_64`) on WSL2 or an AWS WorkSpace, with `sudo`
- A **USAi API key**
- A **GitHub account** (required when opening pull requests from Forge)
- About 10 GB of free disk space and 20 minutes for the first build

## Install

Open an Ubuntu terminal and run one command at a time:

```sh
git clone https://github.com/GSA/the_engineer.git ~/engineer
cd ~/engineer
./engineer install
```

The installer explains each step and asks before changing your system:

1. **System packages.** Installs required Ubuntu packages with `sudo`. On WSL2,
   it can enable `systemd`; if it does, run `wsl --shutdown` in PowerShell,
   reopen Ubuntu, and run `./engineer install` again.
2. **Copilot CLI.** Asks whether to set up Copilot CLI on USAi alongside Pi. If
   you already have a licensed `copilot` setup, Engineer keeps your `~/.copilot`
   untouched and runs USAi Copilot in its own profile via `./engineer copilot`.
3. **Developer tools.** Asks whether to build Forge, Kata, and roborev. Answer
   `no` if you only want Pi and AgentsView; add them any time with
   `./engineer install --dev-tools yes`.
4. **Build and services.** Compiles the selected tools from pinned source (10–20
   minutes on the first run) and starts them as user `systemd` services.
5. **USAi API key.** Prompts for your key (input stays hidden) and verifies it
   against USAi before saving.
6. **GitHub login.** Prints a one-time device code to sign in to GitHub
   (optional without developer tools).
7. **Health check.** Runs `./engineer doctor` and prints your local dashboard
   links.

Open a new terminal when it finishes so `engineer` is on your `PATH`. If
anything interrupts setup, fix the reported issue and rerun `./engineer install`
— it resumes safely and remembers your choices (`--copilot yes|no` and
`--dev-tools yes|no` override them).

## Everyday commands

```sh
./engineer pi          # start Pi on USAi
./engineer copilot     # start Copilot CLI on USAi (if enabled)
./engineer status      # check service health and print dashboard URLs
./engineer start       # start background services (they also start at login)
./engineer stop        # stop background services (keeps all data)
./engineer doctor      # verify setup; prints the exact fix command for any issue
./engineer login       # sign in to GitHub for pull requests
./engineer preflight   # check that a repo branch is ready to push and open a PR
```

Open the local dashboards in your browser (without developer tools, only
AgentsView runs):

| Dashboard | Local URL |
| --- | --- |
| **Forge** (workspaces & PRs) | http://127.0.0.1:18091/ |
| **Kata** (task board) | http://127.0.0.1:17777/kata |
| **roborev** (code reviews) | http://127.0.0.1:17374/reviews |
| **AgentsView** (session history) | http://127.0.0.1:18080/ |

## Work on a Git repository

Connect each repository you want agents to work on (requires developer tools):

```sh
./engineer add-repo ~/path/to/your-repo
```

This command registers the repository in Forge, binds a Kata project
(`.kata.toml`), installs roborev commit hooks (`.roborev.toml`), and adds a
local `pre-push` guard that blocks direct pushes to `main`. Commit `.kata.toml`
and `.roborev.toml` on a feature branch through a pull request.

Next, open **Forge**, pick the repository, create or select a task, and launch
**Pi (Sonnet)**. The agent works in an isolated branch, roborev reviews its
commits, and the agent opens a pull request for you. **Only a human merges.**

For Jira refinement instead of coding, select **Pi (Jira refinement)** and
specify the work scope and target Kata project. It discovers tickets from Collector; no
Jira key is needed. It records linked Katas without a human
approval step. Audit them at the Ready for Test debrief. See the
[intake guide](context/jira-intake.md) for Collector setup and the audit query.

## Keys and models

```sh
./engineer key       # add or rotate your USAi API key (hidden prompt)
./engineer models    # pick your coding model and review model
```

- **Pocket Engineer:** If Pocket Engineer is already installed in your home,
  `./engineer install` offers to reuse its USAi key. Engineer checks the key
  with USAi, saves its own private copy, and does not change Pocket Engineer's
  files. Pocket Engineer's Ubuntu 24.04 (Python 3.12) is too old for Engineer;
  the install then stops and points to
  [Try Engineer in a second WSL distro](docs/try-in-a-second-wsl-distro.md).
- **Key rotation:** Paste the new key at the hidden prompt. Engineer tests it
  with USAi before overwriting `.local/environment/secrets/usai-api-key`.
  Reopen any running Pi or Copilot terminals so they use the new key.
- **Cross-family review:** Default models are `claude-sonnet-5.6` for coding
  and `gpt-6.1-sol-latest-guardrails-defaultv2` for review. Coding and review
  deliberately use different model families so one model checks another's blind
  spots.
- **Copilot models:** On USAi, Copilot CLI supports Claude models only, so its
  selector lists Claude models.
- **Prompt safety:** Agents run under your Linux user account. Never paste keys
  into chat or Git, and treat untrusted files or prompts with care.

## Windows desktop shortcuts (WSL)

On Ubuntu in WSL, `./engineer install` also puts shortcuts on your Windows
desktop, so you can use Engineer without a terminal. Rerunning install
refreshes them. All names start with `Engineer - `, so they never clash with
[Pocket Engineer](https://github.com/GSA/pocket-engineer) shortcuts.

| Shortcut | What it does |
| --- | --- |
| **Engineer - Install or repair** | Runs `./engineer install` |
| **Engineer - Start** | Starts the services, then opens every web page |
| **Engineer - Stop** | Stops the services (your data is kept) |
| **Engineer - Open Forge / Kata / roborev / AgentsView** | Starts the services if needed, then opens that web page (developer tools only, except AgentsView) |
| **Engineer - Pi on USAi** / **Copilot on USAi** | Starts the services if needed, then opens the assistant |
| **Engineer - Update USAi key** | The hidden key prompt (`./engineer key`) |

Keep the **Start** window open (minimize it) while you work: Windows can stop
Ubuntu when nothing uses it. A shortcut never holds your key. If a shortcut
cannot finish, its window shows the reason and waits for Enter.
`./engineer uninstall` removes only these shortcuts. Each shortcut runs
`./engineer launch ACTION` inside your Ubuntu; the ports and links come from the
same settings as `./engineer status`.

## Update and uninstall

```sh
./engineer install --dev-tools yes   # add Forge, Kata, and roborev (`no` removes their services)
./engineer update                    # pull the latest Engineer and rebuild (keeps your data)
./engineer uninstall                 # remove services and CLI links (keeps your data)
./engineer uninstall --purge         # also delete local tasks, reviews, sessions, and settings
```

Uninstalling removes only what `./engineer install` created. System Ubuntu
packages, your personal `~/.pi` and `~/.copilot` configs, and your Git
repositories remain untouched.

## Working effectively with AI agents

Treat every agent output like a draft from a fast, confident junior teammate:

- **Best for:** exploring unfamiliar code, drafting implementations, writing
  and running tests, and executing clear step-by-step plans. Ask Pi to
  "brainstorm" first — Superpowers prompts it to clarify requirements and write
  a plan before editing code.
- **Needs human judgment:** choosing what to build, validating business impact,
  approving security-sensitive changes, and merging pull requests.
- **Built-in guardrails:** roborev checks commits with a second model, local
  hooks block pushes to `main` and `gh pr merge`, AgentsView records every
  session, and your USAi key stays out of shell environments.
- **Keep tasks small:** Models sound certain even when wrong, lose detail in
  long sessions, and only know what is in the repo and prompt. Scope one change
  per workspace.

## Troubleshooting

1. Run `./engineer doctor`. Every reported failure includes the command to fix
   it.
2. Re-run `./engineer install`. It is idempotent and repairs missing pieces.
3. Behind a TLS-inspecting corporate proxy (such as Zscaler), install your
   organization's root CA into Ubuntu's system trust store; see
   [advanced.md](docs/advanced.md#tls-inspecting-corporate-proxies).
4. Still stuck? Share the `./engineer doctor` output in your team channel (it
   never prints your key).

## Related projects and documentation

Engineer is the local agentic coding platform in a four-product suite at GSA.
Each product has its own authority: the Collector acquires raw source bytes
(Bronze), the Librarian builds business context and process ontology (Silver),
the Explorer analyzes code and cloud wiring and correlates it across domains
(Silver and Gold), and Engineer runs the coding workstation and operator
console. Engineer needs neither the Librarian nor the Explorer to install or
run.

| Repository | Role |
| --- | --- |
| [Pocket Engineer](https://github.com/GSA/pocket-engineer) | One-click Windows installer for Copilot CLI, Pi, and AgentsView on USAi |
| **Engineer** (`GSA/the_engineer`) | Full local AI engineering workstation (Pi, Copilot, Forge, Kata, roborev, AgentsView) |
| [The Collector](https://github.com/GSA/the_collector) | Read-only source connectors (Jira, Confluence, Gmail, dropbox) with SHA-256 provenance |
| [The Librarian](https://github.com/GSA/the_librarian) | Reviewed, source-cited business context corpus served to agents over MCP |
| The Explorer (`GSA/the_explorer`, planned) | Code and cloud Silver analysis plus cross-domain Gold correlation (archival, refactors, consolidation) |

Further reading in this repository:

- [docs/advanced.md](docs/advanced.md) — lower-level `local_env.py` commands,
  corporate proxies, Jira intake, optional Librarian bindings, and configuration
- [dist/README.md](dist/README.md) — source-build installer internals and
  container acceptance checks
- [docs/try-in-a-second-wsl-distro.md](docs/try-in-a-second-wsl-distro.md) —
  test Engineer safely in a second WSL2 instance
- [CONTRIBUTING.md](CONTRIBUTING.md) — human and AI-assisted contribution guide

## License

This project is in the public domain within the United States, and copyright
and related rights in the work worldwide are waived through the
[CC0 1.0 Universal public domain dedication](LICENSE.md). Submodules (`forge/`,
`kata/`, `roborev/`, `agentsview/`, `superpowers/`) and downloaded toolchains
retain their upstream open-source licenses. See [CONTRIBUTING.md](CONTRIBUTING.md)
for contribution guidelines.

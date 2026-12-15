# Contributing to Engineer

This guide is for human contributors — please read it before opening your first
pull request. If you are configuring a coding agent, point it at
[AGENTS.md](AGENTS.md) and [`context/`](context/) instead.

We welcome changes that leave Engineer easier to understand, safer to change,
and more useful than before.

Our central quality standard is **durability**. A capable engineer should be
able to understand what changed, why it changed, which invariants matter, and
how the behavior is protected using only the repository's lasting artifacts.
They should not need the original agent session, temporary planning documents,
task identifiers, review-job identifiers, machine-specific paths, or private
context.

The repository's [AGENTS.md](AGENTS.md) is written for autonomous coding
agents. Human contributors do not need to follow its agent workflow
instructions verbatim, while its engineering standards — test style,
configuration isolation, secret-free defaults, and content hygiene — apply to
every contribution regardless of who or what wrote it.

## Before you start

- Read the code and [`context/`](context/) documents around the behavior you
  want to change and understand the boundaries and invariants they preserve.
- Open a [GitHub issue](https://github.com/GSA/the_engineer/issues) before
  investing heavily in a substantial architecture, installer, service, or
  user-experience change.
- Keep the contribution focused. Separate unrelated cleanup so reviewers can
  reason about each change on its own.
- Keep this public repository free of private project names, customer data,
  controlled or non-public information, internal hostnames, credentials, live
  session data, and absolute machine paths; use synthetic fixtures only.

## Repository model

Deliver changes on feature branches through pull requests against `main`; never
push directly to `main`.

- Branch from `main`, keep history clean, and re-run the relevant checks after
  rebasing onto a moved `main`.
- Preserve upstream submodule history and licenses (`forge/`, `kata/`,
  `roborev/`, `agentsview/`, `superpowers/`). Read a submodule's instructions
  before proposing changes to it.

## Build a durable contribution

Code should communicate its responsibilities and failure modes clearly. Follow
existing architecture and naming, prefer the Python standard library and small,
focused interfaces, and avoid unrelated refactoring. Optimize for the engineer
who will debug or extend the work months from now.

Tests are part of the artifact, not evidence attached after the fact. New
features and bug fixes need tests that exercise observable behavior, important
failure modes, and invariants. Avoid tests that merely duplicate the
implementation.

## Validate your work

Run the checks relevant to the files and behavior you changed (Python 3.14+ and
the Bun version in `scripts/toolchain.env`):

```bash
python3 -m pip install '.[test]'   # in a virtual environment
python3 -m unittest discover -s dist -p 'test_*.py'
python3 -m unittest discover -s scripts -p 'test_*.py'
python3 -m unittest discover -s tests -p 'test_context_*.py'
bun test scripts/audit-compare.test.mjs scripts/pi-extensions
for f in dist/install.sh dist/container/run-acceptance.sh engineer; do bash -n "$f"; done
```

If you cannot run a platform-specific check (such as rootless Podman fresh-host
acceptance), say so plainly when handing off the change. Never claim a check
passed without its current output.

## Review locally with roborev

We recommend using [roborev](https://www.roborev.io/) during development. Early
adversarial feedback catches correctness, testing, and maintainability problems
while the change is still fresh.

The repository ships a [`.roborev.toml`](.roborev.toml) with affirmative review
guidelines. Before opening a pull request, run one whole-branch review:

```bash
roborev review --branch --wait --min-severity medium
```

Automated findings require judgment: confirm presence, reachability, and scope,
fix legitimate issues in follow-up commits, and explain in the pull request
conversation when a finding is inapplicable. Automated review complements human
judgment; maintainers make the merge decision.

## AI-assisted contributions

AI-assisted work is welcome and meets the same standard as any other.

- End the pull request description with `Model used:` and the model, such as
  `Model used: Claude Sonnet 5.5` or `Model used: Gemini 4 Carbon`.
- Add a `Co-authored-by:` trailer for the tool to each commit it wrote, and to
  the end of the pull request description. Squash-merge keeps only the
  description, so a trailer left on a single commit is lost.
- You are responsible for the change. Be ready to explain any line of it in
  review.

## Open a reviewable pull request

Keep the pull request focused enough that a reviewer can understand its purpose
and risk. The title should describe the durable outcome, not the activity used
to produce it.

Write the description for a quality-conscious engineer who did not participate
in creating the change. Explain:

- why the change is needed;
- what the code does now;
- important design decisions and preserved invariants;
- tradeoffs and known limitations; and
- where reviewer attention is most valuable.

Do not require reviewers to reconstruct the rationale from the diff, an agent
transcript, or temporary plans, and do not add boilerplate test checklists; CI
reports the standard checks directly.

## Public domain (CC0 1.0)

This project is in the public domain within the United States, and copyright
and related rights in the work worldwide are waived through the
[CC0 1.0 Universal public domain dedication](LICENSE.md).

All contributions to this project will be released under the CC0 dedication. By
submitting a pull request or issue, you agree to comply with this waiver of
copyright interest and adhere to the
[GSA Code of Conduct](https://github.com/GSA/open-source-policy/blob/master/CODE_OF_CONDUCT.md).

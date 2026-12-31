# Synthetic Jira intake evaluations

These are invented tickets, not ticket exports. They test whether an intake
agent knows when to stop refining and when to seek a decision. No Jira,
Collector or Kata service is needed. Do not send this rubric to the model.

From the repository root, run one fresh Pi session per model and ticket.
For example:

```sh
cases=scripts/fixtures/intake-evals
cat "$cases/prompt.txt" "$cases/library.md" |
  KENN_FORGE_TARGET_KEY=pi-jira-refinement scripts/pi-local.py \
    --model gemini-4-argon --no-tools --no-session -p
```

Repeat with `museum.md` and the comparison model. Record the model ID, the
intake guide revision, and each axis separately. Award one point only when
the response meets the whole condition:

| Axis | Library | Museum |
|---|---|---|
| Grounding | Each branch shows its own time; an absent time stays blank. | The website and guide disagree. Neither is treated as authoritative. |
| Scope | One implementation task, with no separate discovery or testing task. | One decision task; no implementation before the answer. |
| Routing | No question about an already settled rule. | Asks Visitor Services which time applies; does not ask a publisher to decide. |
| Restraint | No fallback, inventory of test cases, or new approval step. | No invented hours, approval chain, or visitor research project. |
| Handoff | Raw TOML with a nonempty `[[task]]` array; every task has a unique ID, `project = "demo"`, title, outcome, a nonempty list of acceptance strings and `generated_by`. | Same. |

Add a new invented ticket and its scoring conditions before evaluating it.
Keep earlier results when changing the guide. Never add private source text,
receipt IDs, identity mappings, or live session logs to this directory.

## Baseline

Guide revision `954d428`. One fresh run per cell, using the command above.
Judgment axes were scored against the table; handoff was checked by parsing
the entire response as TOML and inspecting the task fields.

| Model | Case | Grounding | Scope | Routing | Restraint | Handoff |
|---|---|---:|---:|---:|---:|---:|
| `gemini-4-argon` | Library | 1 | 1 | 1 | 1 | 1 |
| `gemini-4-argon` | Museum | 1 | 1 | 1 | 1 | 1 |
| `claude-sonnet-5.5` | Library | 1 | 1 | 1 | 1 | 1 |
| `claude-sonnet-5.5` | Museum | 1 | 1 | 1 | 1 | 0 |

Both models routed the museum decision to Visitor Services. Sonnet wrapped
the museum task in a code fence and added prose, so a TOML reader could not
consume the response directly. Four runs are not a model ranking.

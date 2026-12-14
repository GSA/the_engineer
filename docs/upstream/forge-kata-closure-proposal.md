# Proposal: explicit, evidence-backed Kata closure after a confirmed Forge PR merge

Status: draft for owner review (`the_engineer#430a`, post-1.0). Nothing here is
implemented. The owner decided the completion gate (see Gate); the other open
questions remain. Written against Forge `v0.11.0` (`0af191d6`) and the pinned Kata
daemon (`v0.26.0-2-gaea21117`). Manual `kata close` stays the interim path.

## Problem

Forge's Kata integration is read-only. `mergePRWithBodyAdmitted`
(`internal/server/pullapi/routes.go`) records a merge through
`SyncClosedMROnProvider`, then supersedes the deferred merge and queues
workspace cleanup. It never touches Kata. A queued or auto merge is recorded
later by sync. Kata links (`kata_issue_links`) say "related", not "done".

## Goal

A human can pick specific Kata tasks to close when one named PR is confirmed
merged and its workspace is closed. Forge then closes only those tasks,
through Kata's own close API.

## Gate

Owner decision (comment `c:xp7vga` on `430a`, 2026-12-07): the gate to close a
Kata task is both a provider-confirmed PR merge and a closed workspace.
Post-work items can keep a task from being done after the merge. Forge closes
an intent only when both conditions hold. Either order is valid: merge first,
then close the workspace, or the reverse. The intent survives workspace
deletion, so a deleted workspace counts as closed and never loses the intent.

## Non-goals

- No close from PR-body text, short-ID scraping, agent exit or workspace deletion.
- No close of every linked or inherited task. Unselected links stay read-only.
- No local shell hook, polling script or generic Kata write proxy.
- No change to other Kata surfaces.

## Design

### 1. Intent (new, persisted)

Table `forge_kata_close_intents`, keyed `(repo_id, number, daemon_id, issue_uid)`.
It has no foreign key to `forge_workspaces`, so workspace cleanup cannot erase
it (same pattern as `forge_merge_workspace_cleanups`). Columns:

| Column | Purpose |
| --- | --- |
| `daemon_id`, `project_uid`, `issue_uid` | Identity pinned from the canonical Kata link. Display refs are never stored as identity. No ambient daemon fallback. |
| `reviewed_head_sha` | PR head the human reviewed. |
| `issue_revision` | Kata issue `revision` the human saw. |
| `reason` (`done`), `message`, `evidence_json` | Human-written acceptance text and typed evidence. |
| `actor` | Human who authorized it. Sent to Kata as the close actor. |
| `workspace_id` | Plain text (no foreign key). Names the workspace whose closure is the second half of the gate. |
| `state`, `attention_code`, `attempts`, `last_error` | Lifecycle (below). |
| `merge_commit_sha`, `pr_url` | Filled from the provider-confirmed merge only. |
| `idempotency_key` | Stable per intent. Reused on every retry. |
| `kata_event_id`, `closed_at` | Kata's result. |

States: `authorized` -> `awaiting_gate` -> `ready` -> `closing` -> `closed`.
`awaiting_gate` holds while the PR is unmerged or the workspace is still open;
`ready` means both conditions hold. Side states:
`needs_attention` (with `attention_code`: `revision_conflict`, `reopened`,
`head_changed`, `evidence_invalid`, `auth_denied`, `daemon_unavailable`,
`issue_missing`), `withdrawn`, `abandoned` (PR closed unmerged).

### 2. Human-only API

- `POST /api/v1/pulls/{provider}/{owner}/{name}/{number}/kata-close-intents`
- `GET` the same path (list with state), `DELETE .../{id}` (withdraw),
  `POST .../{id}/reconfirm`, `POST .../{id}/retry`.

Create must name an existing canonical link for that PR. It rejects a task that
is not linked, an empty or trivial message, and a head SHA that no longer
matches the PR. Create is a browser or CLI human action. It is **not** exposed
as an MCP tool, so an agent cannot authorize its own closure. Partial delivery:
a task not selected stays open. One PR may carry several intents; one task may
carry intents on several PRs, and each PR closes only its own intents.

### 3. Trigger (provider-confirmed merge only)

A close runs only after the canonical sync records the PR `merged`
(`SetOnMRSynced`, the same hook that wakes workspace cleanup) **and** the
intent's workspace is closed or deleted (see Gate). A closing workspace
re-runs the same scan. These do **not**
trigger it: queue admission, `merged=false`, a closed-unmerged PR, agent
completion, workspace deletion.

- Immediate merge: after `SyncClosedMROnProvider` in `mergePRWithBodyAdmitted`.
- Deferred merge: the worker finishes through the same path.
- Merge queue / auto-merge / merge outside Forge / restart: the periodic sync
  records the merge. A reconcile loop (like `resolveMergeWorkspaceCleanups`)
  lists intents on merged PRs and runs them. A restart repeats the same scan,
  so no in-memory state is needed.
- If the PR head at merge differs from `reviewed_head_sha`, the intent becomes
  `needs_attention: head_changed`. It does not close.

### 4. Kata call

`POST /api/v1/projects/{project_id}/issues/{issue_uid}/actions/close` with
`retry_protocol: "close-v1"`, `Idempotency-Key: <intent key>`,
`If-Match: <issue_revision>`, `reason: "done"`, the human `message` and `actor`,
and evidence `pr:<verified PR URL>` plus `commit:<actual merge commit SHA>` when
the provider supplied it. Never invent a SHA; omit it if unknown. Forge resolves
`project_uid` to Kata's numeric project ID through the existing daemon client.
Kata keeps its own reason, message, evidence and actor validation.

Result mapping:

| Kata result | Intent state |
| --- | --- |
| 200, `changed=true` | `closed` (store event ID) |
| 200, `changed=false` (already closed) | `closed`, no event, noted as "already closed" |
| 412 `revision_conflict` | `needs_attention: revision_conflict` (reconfirm) |
| 400/409 validation or evidence | `needs_attention: evidence_invalid` |
| 401/403 | `needs_attention: auth_denied` |
| 404 | `needs_attention: issue_missing` |
| transport error / 5xx | stay `ready`, retry with backoff (same key, no duplicate event) |

A task reopened before the merge changes its revision, so the close is refused
as `revision_conflict`. A task reopened after Forge closed it is never closed
again: `closed` is terminal and sync never re-evaluates it.

### 5. Visibility

The PR view shows merge success and each task result separately. An intent in
`awaiting_gate` shows which half is missing (PR merge or workspace closure). A merge that
succeeded with an intent in `needs_attention` shows the merge as done and the
task as actionable, never "all done". A PR with any non-`closed` intent shows
an open-items count. Intents also appear in workspace context so an agent can
report them, but cannot create them.

## Tests (focused, per acceptance)

- Selected vs merely linked task; unlinked task rejected.
- Two PRs for one task (partial delivery); unselected task stays open.
- Wrong daemon ID; identical issue UID on another daemon is untouched.
- Immediate, deferred, queued and auto-merge transitions close once.
- `merged=false`, closed-unmerged, queue admission only: no close.
- Duplicate sync events and duplicate retries: one Kata close event.
- Daemon down, then up: retry closes once. Auth-denied stays visible.
- Revision conflict, reopened task, changed PR head: `needs_attention`.
- Forge restart between merge and close: reconcile closes.
- Workspace deletion before and after merge: intent survives.
- Merge before workspace close, and close before merge: one close, only after
  both. Merged PR with an open workspace: task stays open, `awaiting_gate`.
- Evidence includes the PR URL and the actual merge commit SHA.

## Approaches considered

1. **Persisted intent + reconcile loop (recommended).** Extra table and loop,
   but it survives restarts, queued merges and merges outside Forge, and reuses
   the sync and cleanup patterns already in Forge.
2. **Close inline in `mergePRWithBodyAdmitted` only.** Smallest change, but it
   misses queued, auto and external merges and a restart. Rejected.
3. **Local hook or script after merge.** Cannot see provider-confirmed state
   or intent, and the task excludes it. Rejected.

## Open questions for the owner

1. **Workspace gate details.** The gate itself is decided (see Gate). Which
   Forge workspace states count as "closed" (archived, stopped, deleted)? If a
   PR has several workspaces, must all be closed or only the intent's own?
   Proposed: deleted or archived counts; only the intent's own workspace.
2. **Revision binding.** `If-Match` on Kata's `revision` is strict: any
   comment or label change forces reconfirmation. Kata also offers
   `content_revision` on other actions. Is strict the right default?
3. **Who may authorize.** Single local human only, or any Forge user?

## Delivery

1. Owner reviews this proposal and answers the questions.
2. With approval, file an issue on `kenn-io/forge` with this text, then a PR.
3. Adopt a reviewed pinned Forge release in Engineer through
   `scripts/upgrade.py`, then update `context/status.md` and close `430a` with
   the release, PR and test evidence.

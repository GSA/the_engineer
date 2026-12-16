# Private scratch space per Forge workspace

Workspaces share `/tmp`, so a fixed name such as `/tmp/pr.md` lets one
workspace's agent overwrite another's file (a PR once received another
workspace's description).

- `scripts/pi-local.py` gives a Forge-launched Pi (one with
  `KENN_FORGE_RUNTIME_SESSION_KEY`) a private `TMPDIR`, `TMP` and `TEMP`:
  `.local/environment/tmp/workspace-<workspace id>/` (mode 0700, from
  `local_env.workspace_tmp_environment`). Sessions of one workspace share it;
  other workspaces and the non-workspace `.local/environment/tmp` do not.
- The coder contract and the Forge workspace policy tell agents to create
  scratch files and PR bodies with `mktemp`, never a fixed `/tmp` name.
- If `gh pr edit` fails (for example the Projects (classic) GraphQL
  deprecation error), update the body with
  `gh api -X PATCH repos/OWNER/REPO/pulls/N -F body=@FILE`.
- Eval: `python3 scripts/eval_workspace_tmp.py [--json]` simulates two
  workspaces writing `pr.md` in sequence with synthetic text: shared scratch
  returns the first workspace the second's body (1/2 read their own); private
  scratch returns each its own (2/2). Tests: `scripts/test_eval_workspace_tmp.py`
  and `test_forge_workspaces_get_private_scratch_directories` in
  `scripts/test_local_env.py`.

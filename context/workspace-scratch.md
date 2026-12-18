# Private scratch space per Forge workspace

Workspaces share `/tmp`, so a fixed name such as `/tmp/pr.md` lets one
workspace's agent overwrite another's file (a PR once received another
workspace's description).

- `scripts/pi-local.py` gives a Forge-launched Pi (one with
  `KENN_FORGE_RUNTIME_SESSION_KEY`) a private `TMPDIR`, `TMP` and `TEMP`:
  `.local/environment/tmp/workspace-<workspace id>/` (mode 0700, from
  `local_env.workspace_tmp_environment`). Sessions of one workspace share it;
  other workspaces and the non-workspace `.local/environment/tmp` do not.
- The coder contract tells agents to create scratch files with `mktemp`, never
  a fixed `/tmp` name; the Forge workspace policy applies that to PR bodies and
  carries the `gh api -X PATCH repos/OWNER/REPO/pulls/N -F body=@FILE` fallback
  for a failing `gh pr edit` (for example the Projects (classic) GraphQL
  deprecation error).
- Test: `test_forge_workspaces_get_private_scratch_directories` in
  `scripts/test_pi_launchers.py` (two workspaces get distinct private scratch).

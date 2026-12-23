# Bounded, observable waits for agent-run commands

Trusted Engineer and Forge agents run tests and other long commands through one
owned process with a total deadline, a durable log and a recorded exit status.
They do not stack `sleep 840`-style waits on a background job. A quiet log is
not completion, and a live PID is not proof of progress.

## Strategy

1. Run the focused tests for the change first. Run the full suite once, as the
   one owned process. After a session reload or resume, read the existing run's
   status; do not start a second full suite.
2. Set the deadline from the repository's CI budget (`timeout-minutes` in the
   workflow or its documented check script) minus setup. Engineer's CI gives the
   Python suites 20 minutes. A repository without a documented budget needs
   one chosen and recorded in Kata or the PR before the full run.
3. Prefer the tool's own completion path: run in the foreground under the
   deadline (the call returns at completion), or, when the tool offers a native
   completion wake for background work, use that. Without one, use bounded
   status checks (`wait --max`, 5 minutes at most) that return at completion.
4. Report command, revision, elapsed time, exit code and test summary. On
   timeout, report partial coverage (last test or stage from the log) and a
   resume condition (for example "rerun module X once the host load is below
   its cores") instead of waiting longer.

## `scripts/bounded-run.py`

```sh
python3 scripts/bounded-run.py run --timeout 1200 -- python3 -m unittest discover -s scripts -p 'test_*.py'
d=$(python3 scripts/bounded-run.py run --detach --timeout 1200 -- CMD...)   # prints the run directory
python3 scripts/bounded-run.py wait "$d" --max 240
python3 scripts/bounded-run.py status "$d"
python3 scripts/bounded-run.py stop "$d"
```

It starts the command in its own session (the supervisor is a child subreaper,
so orphaned and `setsid` descendants stay tracked while it lives), writes `output.log` (size-capped),
`tail.log` and `status.json` (0700 run directory, default under `$TMPDIR`),
and stops the whole owned session on deadline, `stop`, SIGINT/SIGTERM/SIGHUP,
leaving no child running. Evidence is kept after every outcome. It is a
wrapper, not a scheduler; a command it did not start is not touched.

| `state` | Meaning | exit code of `run`/`wait`/`status` |
| --- | --- | --- |
| `running` | supervisor alive; `processes`, `seconds_since_output` and `load_average` show whether it moves | 75 |
| `completed` | command exited 0 | 0 |
| `failed` | command exited nonzero (`exit_code`) | that code |
| `timed_out` | deadline reached; owned processes stopped | 124 |
| `interrupted` | signal, `stop`, or a dead supervisor (`supervisor_lost`) | 130 |

`status.json` also holds the working directory, git revision and dirty flag,
`elapsed_s`, the raw `child_exit`, and `summary` (last output lines).

## Diagnosing slow work

Read `status`: `seconds_since_output` and the last log lines name the stage;
`processes` lists the owned process tree with CPU seconds and state. Compare
CPU seconds between two checks: growth means CPU-bound; state `D` with flat CPU
means I/O wait (`cat /proc/PID/stack`, `iostat`, SQLite temp databases);
a high `load_average` relative to cores means the host is the bottleneck, not
necessarily the test. None of these proves a deadlock.

## Stopping safely

Use `stop <run dir>`. It signals only the session the run started (SIGTERM,
then SIGKILL) and verifies the start times recorded in `status.json`, so reused
PIDs, other workspaces and shared services are not touched. Never `pkill` by
name. After a crashed owner session, `status` reports `interrupted` with
`supervisor_lost`; `stop` then reaps the leftover session and keeps the logs; a descendant that
already escaped to init cannot be tied back, so check `ps` for it.

For live diagnostics outside tests (HTTP sweeps, vault scans), apply the same
shape: a total deadline, a request cap including retries, per-request timeouts
within the remaining deadline, batch progress and durable evidence.

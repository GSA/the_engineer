#!/usr/bin/env python3
"""Run one command under a total deadline with a durable log and exit status.

For agent-run test suites and other long commands. The command runs in its own
process group. Output goes to a bounded log, a heartbeat file records progress,
and the deadline, an interrupt or `stop` terminates the whole group, so no owned
child outlives the run. Logs and status are kept after every outcome.

  bounded-run.py run --timeout SECONDS [--detach] [--dir DIR] [--cwd DIR] -- CMD...
  bounded-run.py status DIR
  bounded-run.py wait DIR [--max SECONDS]
  bounded-run.py stop DIR

States: running, completed (exit 0), failed (nonzero exit), timed_out,
interrupted (signal, `stop`, or a supervisor that died). Exit codes of `run`,
`wait` and `status`: the command's own code for completed/failed, 124 timed out,
130 interrupted, 75 still running. Read `state` in the JSON for the outcome.
"""

import argparse
from collections import deque
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import time

import private_io

TERMINAL = ("completed", "failed", "timed_out", "interrupted")
EXIT_TIMED_OUT = 124
EXIT_INTERRUPTED = 130
EXIT_RUNNING = 75
HEARTBEAT_SECONDS = 2.0
TAIL_BYTES = 64 * 1024
DEFAULT_LOG_BYTES = 4 * 1024 * 1024
GRACE_SECONDS = 5.0
STATUS = "status.json"
CLK_TCK = os.sysconf("SC_CLK_TCK")


def proc_stat(pid):
    """Fields of /proc/PID/stat as a dict, or None when the process is gone."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    head, _, tail = raw.rpartition(")")
    fields = tail.split()
    if len(fields) < 20:
        return None
    return {"pid": int(pid), "comm": head.partition("(")[2], "state": fields[0], "ppid": int(fields[1]),
            "pgrp": int(fields[2]), "session": int(fields[3]), "cpu_s": round((int(fields[11]) + int(fields[12])) / CLK_TCK, 2),
            "start": int(fields[19])}


def group_members(pgid, since_start=0, root=None):
    """Live (non-zombie) processes this run owns.

    Owned: the leader's session, plus every descendant of `root` (the supervisor, a
    child subreaper, so orphans and `setsid` children stay under it; after a lost
    supervisor, the leader). Only processes started with the leader qualify.
    """
    procs = {}
    for entry in os.scandir("/proc"):
        if entry.name.isdigit() and (stat := proc_stat(entry.name)):
            procs[stat["pid"]] = stat
    children = {}
    for stat in procs.values():
        children.setdefault(stat["ppid"], []).append(stat["pid"])
    owned, queue = {pid for pid, stat in procs.items() if stat["session"] == pgid}, [root or pgid]
    while queue:
        for pid in children.get(queue.pop(), []):
            if pid not in owned:
                owned.add(pid)
                queue.append(pid)
    return [procs[pid] for pid in owned
            if procs[pid]["state"] != "Z" and procs[pid]["start"] >= since_start and pid != os.getpid()]


def become_subreaper():
    """Adopt orphaned descendants (Linux PR_SET_CHILD_SUBREAPER) so they stay trackable."""
    try:
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)
    except (OSError, AttributeError):
        pass


def terminate_group(pgid, since_start=0, grace=GRACE_SECONDS, root=None):
    """SIGTERM, then SIGKILL after `grace`, the owned group; returns how many members were signalled."""
    members = group_members(pgid, since_start, root)
    if not members:
        return 0
    count = len(members)
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        for member in group_members(pgid, since_start, root):  # children in their own session or group
            try:
                os.kill(member["pid"], sig)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and group_members(pgid, since_start, root):
            time.sleep(0.05)
        if not group_members(pgid, since_start, root):
            break
    return count


def load_status(run_dir):
    return json.loads((Path(run_dir) / STATUS).read_text(encoding="utf-8"))


def write_status(run_dir, status):
    status["updated_at"] = time.time()
    private_io.atomic_write(Path(run_dir) / STATUS, json.dumps(status, indent=2) + "\n")


def git_revision(cwd):
    def git(*args):
        done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None
    revision = git("rev-parse", "HEAD")
    return {"revision": revision, "dirty": bool(git("status", "--porcelain", "-uno"))} if revision else {}


def tail_summary(path, lines=10):
    try:
        text = Path(path).read_bytes()[-TAIL_BYTES:].decode("utf-8", errors="replace")
    except OSError:
        return []
    return [line for line in text.splitlines() if line.strip()][-lines:]


class Supervisor:
    def __init__(self, run_dir, command, timeout, cwd, log_bytes, progress):
        self.run_dir, self.command, self.timeout = Path(run_dir), command, timeout
        self.cwd, self.log_bytes, self.progress = cwd, log_bytes, progress
        self.stop_signal = None

    def on_signal(self, signum, _frame):
        self.stop_signal = self.stop_signal or signum

    def run(self):
        for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(name, self.on_signal)
        become_subreaper()
        log_path, tail_path = self.run_dir / "output.log", self.run_dir / "tail.log"
        started, begun = time.time(), time.monotonic()
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        try:
            child = subprocess.Popen(self.command, cwd=self.cwd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as error:
            status = {"state": "failed", "exit_code": 127, "error": str(error), "command": self.command,
                      "cwd": str(self.cwd), "started_at": started, "run_dir": str(self.run_dir), "summary": [str(error)],
                      "elapsed_s": 0, "log": str(log_path), "tail_log": str(tail_path)}
            log_path.write_text(f"{error}\n", encoding="utf-8")
            write_status(self.run_dir, status)
            return 127
        own = proc_stat(child.pid) or {}
        status = {"state": "running", "command": self.command, "cwd": str(self.cwd), **git_revision(self.cwd),
                  "run_dir": str(self.run_dir), "started_at": started, "deadline_s": self.timeout,
                  "supervisor_pid": os.getpid(), "supervisor_start": (proc_stat(os.getpid()) or {}).get("start"),
                  "child_pid": child.pid, "child_start": own.get("start", 0), "output_bytes": 0, "dropped_bytes": 0,
                  "last_output_at": None, "summary": [], "log": str(log_path), "tail_log": str(tail_path)}
        write_status(self.run_dir, status)
        tail, written, dropped = deque(), 0, 0
        tail_size, last_output, last_beat, last_note = 0, None, 0.0, begun
        selector = selectors.DefaultSelector()
        selector.register(child.stdout, selectors.EVENT_READ)
        state = None
        with open(log_path, "wb") as log:
            while True:
                events = selector.select(timeout=0.25)
                for _ in events:
                    chunk = os.read(child.stdout.fileno(), 65536)
                    if not chunk:
                        selector.unregister(child.stdout)
                        break
                    last_output = time.time()
                    room = max(0, self.log_bytes - written)
                    log.write(chunk[:room])
                    log.flush()
                    written += min(room, len(chunk))
                    dropped += max(0, len(chunk) - room)
                    tail.append(chunk)
                    tail_size += len(chunk)
                    while tail_size - len(tail[0]) >= TAIL_BYTES:
                        tail_size -= len(tail.popleft())
                now = time.monotonic()
                if child.poll() is not None and (not events or not selector.get_map()):
                    break  # leader exited and its pipe is drained; leftovers are cleaned up below
                if self.stop_signal:
                    state = "interrupted"
                    break
                if now - begun >= self.timeout:
                    state = "timed_out"
                    break
                if now - last_beat >= HEARTBEAT_SECONDS:
                    last_beat = now
                    tail_path.write_bytes(b"".join(tail)[-TAIL_BYTES:])
                    status.update(output_bytes=written, dropped_bytes=dropped, last_output_at=last_output,
                                  summary=tail_summary(tail_path))
                    write_status(self.run_dir, status)
                if self.progress and now - last_note >= self.progress:
                    last_note = now
                    quiet = f"{time.time() - last_output:.0f}s ago" if last_output else "no output yet"
                    print(f"[bounded-run] running {now - begun:.0f}s of {self.timeout:.0f}s; last output {quiet}; "
                          f"{written} log bytes", file=sys.stderr, flush=True)
        cleaned = terminate_group(child.pid, own.get("start", 0), root=os.getpid())
        child_exit = exit_code = child.wait()
        if state is None:
            state = "completed" if exit_code == 0 else "failed"
        else:
            exit_code = EXIT_TIMED_OUT if state == "timed_out" else 128 + (self.stop_signal or signal.SIGTERM)
        tail_path.write_bytes(b"".join(tail)[-TAIL_BYTES:])
        status.update(state=state, exit_code=exit_code, child_exit=child_exit, output_bytes=written, dropped_bytes=dropped,
                      last_output_at=last_output, elapsed_s=round(time.monotonic() - begun, 2),
                      leftover_processes_stopped=cleaned if state in ("completed", "failed") else None,
                      processes_stopped=cleaned if state in ("timed_out", "interrupted") else None,
                      summary=tail_summary(tail_path))
        write_status(self.run_dir, status)
        return exit_code_for(status)


def exit_code_for(status):
    state = status["state"]
    if state == "running":
        return EXIT_RUNNING
    if state == "timed_out":
        return EXIT_TIMED_OUT
    if state == "interrupted":
        return EXIT_INTERRUPTED
    return status["exit_code"]


def observe(run_dir):
    """Current status; a `running` record whose supervisor died is reported as interrupted."""
    status = load_status(run_dir)
    if status["state"] != "running":
        return status
    supervisor = proc_stat(status["supervisor_pid"])
    alive = bool(supervisor) and supervisor["start"] == status["supervisor_start"] and supervisor["state"] != "Z"
    members = group_members(status["child_pid"], status["child_start"],
                            status["supervisor_pid"] if alive else None)
    now = time.time()
    status["elapsed_s"] = round(now - status["started_at"], 1)
    status["seconds_since_output"] = round(now - status["last_output_at"], 1) if status["last_output_at"] else None
    status["processes"] = [{k: m[k] for k in ("pid", "state", "cpu_s", "comm")} for m in members]
    try:
        status["load_average"] = os.getloadavg()[0]
    except OSError:
        pass
    if not alive:
        status.update(state="interrupted", supervisor_lost=True, exit_code=None)
    return status


def report(status):
    print(json.dumps(status, indent=2))
    return exit_code_for(status)


def command_run(args):
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        print("bounded-run: no command given", file=sys.stderr)
        return 2
    cwd = Path(args.cwd).resolve()
    if args.dir:
        run_dir = Path(args.dir)
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=args.adopt_dir)
    else:
        run_dir = Path(tempfile.mkdtemp(prefix="bounded-run-"))
    if args.detach:
        spawned = subprocess.Popen(
            [sys.executable, __file__, "run", "--timeout", str(args.timeout), "--dir", str(run_dir), "--adopt-dir", "--cwd",
             str(cwd), "--log-bytes", str(args.log_bytes), "--progress", "0", "--", *command],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=open(run_dir / "supervisor.log", "wb"), start_new_session=True)
        deadline = time.monotonic() + 10
        while not (run_dir / STATUS).exists():
            if spawned.poll() is not None or time.monotonic() > deadline:
                print(f"bounded-run: supervisor did not start; see {run_dir}/supervisor.log", file=sys.stderr)
                return 2
            time.sleep(0.05)
        print(run_dir)
        return 0
    print(f"[bounded-run] run dir {run_dir}", file=sys.stderr, flush=True)
    code = Supervisor(run_dir, command, args.timeout, cwd, args.log_bytes, args.progress).run()
    status = load_status(run_dir)
    print(f"[bounded-run] {status['state']} exit={status['exit_code']} elapsed={status['elapsed_s']}s "
          f"log={status['log']}", file=sys.stderr)
    for line in status["summary"]:
        print(line)
    return code


def command_status(args):
    return report(observe(args.dir))


def command_wait(args):
    deadline = time.monotonic() + args.max
    while True:
        status = observe(args.dir)
        if status["state"] != "running" or time.monotonic() >= deadline:
            return report(status)
        time.sleep(0.5)


def command_stop(args):
    status = observe(args.dir)
    if status["state"] != "running" and not status.get("supervisor_lost"):
        return report(status)
    if not status.get("supervisor_lost"):
        os.kill(status["supervisor_pid"], signal.SIGTERM)
        deadline = time.monotonic() + GRACE_SECONDS + 10
        while time.monotonic() < deadline and observe(args.dir)["state"] == "running":
            time.sleep(0.2)
        return report(observe(args.dir))
    recorded = load_status(args.dir)
    stopped = terminate_group(recorded["child_pid"], recorded["child_start"])
    recorded.update(state="interrupted", exit_code=None, supervisor_lost=True, processes_stopped=stopped,
                    elapsed_s=round(time.time() - recorded["started_at"], 1),
                    summary=tail_summary(recorded["tail_log"]))
    write_status(args.dir, recorded)
    return report(recorded)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run", help="run a command under a deadline")
    run.add_argument("--timeout", type=float, required=True, help="total seconds before the group is stopped")
    run.add_argument("--detach", action="store_true", help="start in the background and print the run directory")
    run.add_argument("--dir", help="new run directory (default: mkdtemp under $TMPDIR)")
    run.add_argument("--adopt-dir", action="store_true", help=argparse.SUPPRESS)
    run.add_argument("--cwd", default=".")
    run.add_argument("--log-bytes", type=int, default=DEFAULT_LOG_BYTES, help="log size cap; the tail is always kept")
    run.add_argument("--progress", type=float, default=60.0, help="seconds between progress lines (0 disables)")
    run.add_argument("command", nargs=argparse.REMAINDER)
    run.set_defaults(handler=command_run)
    for name, handler, text in (("status", command_status, "show the run state and live processes"),
                                ("wait", command_wait, "wait up to --max seconds for a final state"),
                                ("stop", command_stop, "stop the owned process group, keeping logs")):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("dir")
        if name == "wait":
            sub.add_argument("--max", type=float, default=300.0)
        sub.set_defaults(handler=handler)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())

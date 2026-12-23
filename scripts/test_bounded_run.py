#!/usr/bin/env python3
"""Synthetic outcome tests for bounded-run: states, exit status, evidence and child cleanup.

Audience: trusted agents and operators running long commands. Every command is a
tiny Python snippet in a temporary directory; nothing touches live services.
"""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
TOOL = str(HERE / "bounded-run.py")
CHILD = ("import subprocess,sys,time;"
         "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(300)']);"
         "open(sys.argv[1],'w').write(str(p.pid));print('started',flush=True);time.sleep(300)")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    return stat != "Z"


class BoundedRunCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bounded-run-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.pids = []
        self.addCleanup(self.reap)

    def reap(self):
        for pid in self.pids:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)

    def tool(self, *args, **kwargs):
        return subprocess.run([sys.executable, TOOL, *args], capture_output=True, text=True, timeout=60, **kwargs)

    def run_command(self, timeout, *command, name="run"):
        run_dir = self.root / name
        done = self.tool("run", "--timeout", str(timeout), "--dir", str(run_dir), "--progress", "0", "--",
                         sys.executable, "-c", *command)
        return done, json.loads((run_dir / "status.json").read_text()), run_dir

    def detached(self, timeout, code, *args, name="bg"):
        run_dir = self.root / name
        self.tool("run", "--detach", "--timeout", str(timeout), "--dir", str(run_dir), "--log-bytes", "1000", "--",
                  sys.executable, "-c", code, *args).check_returncode()
        return run_dir

    def child_pid(self, pid_file):
        deadline = time.monotonic() + 10
        while not pid_file.exists() or not pid_file.read_text():
            self.assertLess(time.monotonic(), deadline, "child never started")
            time.sleep(0.05)
        pid = int(pid_file.read_text())
        self.pids.append(pid)
        return pid

    def test_success_keeps_exit_zero_and_summary(self):
        done, status, run_dir = self.run_command(30, "print('3 tests OK')")
        self.assertEqual((done.returncode, status["state"], status["exit_code"]), (0, "completed", 0))
        self.assertIn("3 tests OK", done.stdout)
        self.assertIn("3 tests OK", (run_dir / "output.log").read_text())

    def test_failure_keeps_the_commands_exit_code(self):
        done, status, run_dir = self.run_command(30, "import sys;print('FAILED (failures=1)');sys.exit(3)")
        self.assertEqual((done.returncode, status["state"], status["exit_code"]), (3, "failed", 3))
        self.assertIn("FAILED", (run_dir / "output.log").read_text())

    def test_timeout_stops_the_child_and_keeps_evidence(self):
        pid_file = self.root / "child.pid"
        started = time.monotonic()
        done, status, run_dir = self.run_command(1.5, CHILD, str(pid_file))
        child = self.child_pid(pid_file)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((done.returncode, status["state"], status["exit_code"]), (124, "timed_out", 124))
        self.assertFalse(alive(child))
        self.assertIn("started", (run_dir / "output.log").read_text())
        self.assertGreaterEqual(status["processes_stopped"], 2)

    def test_quiet_process_is_running_not_complete_then_stop_cleans_up(self):
        pid_file = self.root / "child.pid"
        run_dir = self.detached(60, CHILD, str(pid_file))
        child = self.child_pid(pid_file)
        waited = self.tool("wait", str(run_dir), "--max", "1")
        status = json.loads(waited.stdout)
        self.assertEqual((waited.returncode, status["state"]), (75, "running"))
        self.assertTrue(any(item["pid"] == child for item in status["processes"]))
        stopped = self.tool("stop", str(run_dir))
        final = json.loads(stopped.stdout)
        self.assertEqual((stopped.returncode, final["state"]), (130, "interrupted"))
        self.assertFalse(alive(child))
        self.assertIn("started", (run_dir / "output.log").read_text())

    def test_detached_completion_is_observable_without_polling_a_pid(self):
        run_dir = self.detached(30, "import sys;print('done');sys.exit(2)")
        waited = self.tool("wait", str(run_dir), "--max", "20")
        self.assertEqual((waited.returncode, json.loads(waited.stdout)["state"]), (2, "failed"))

    def test_lost_supervisor_reports_interrupted_and_stop_reaps_the_child(self):
        pid_file = self.root / "child.pid"
        run_dir = self.detached(60, CHILD, str(pid_file))
        child = self.child_pid(pid_file)
        supervisor = json.loads((run_dir / "status.json").read_text())["supervisor_pid"]
        os.kill(supervisor, signal.SIGKILL)
        for _ in range(100):
            if not alive(supervisor):
                break
            time.sleep(0.05)
        seen = json.loads(self.tool("status", str(run_dir)).stdout)
        self.assertEqual((seen["state"], seen["supervisor_lost"]), ("interrupted", True))
        self.assertTrue(alive(child))
        stopped = json.loads(self.tool("stop", str(run_dir)).stdout)
        self.assertEqual(stopped["state"], "interrupted")
        self.assertFalse(alive(child))
        self.assertIn("started", "\n".join(stopped["summary"]))

    def test_log_is_capped_but_the_tail_survives(self):
        run_dir = self.root / "big"
        self.tool("run", "--timeout", "30", "--dir", str(run_dir), "--log-bytes", "1000", "--progress", "0", "--",
                  sys.executable, "-c", "print('x'*5000);print('LAST LINE')")
        status = json.loads((run_dir / "status.json").read_text())
        self.assertLessEqual((run_dir / "output.log").stat().st_size, 1000)
        self.assertGreater(status["dropped_bytes"], 0)
        self.assertIn("LAST LINE", (run_dir / "tail.log").read_text())

    def test_launch_failure_reports_127_without_a_traceback(self):
        done = self.tool("run", "--timeout", "5", "--dir", str(self.root / "nope"), "--", "/nonexistent/command")
        self.assertEqual(done.returncode, 127)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(json.loads((self.root / "nope/status.json").read_text())["state"], "failed")

    def test_session_escaping_child_is_stopped_on_timeout(self):
        pid_file = self.root / "escaped.pid"
        code = ("import subprocess,sys,time;"
                "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(300)'],start_new_session=True);"
                "open(sys.argv[1],'w').write(str(p.pid));time.sleep(300)")
        done, status, _ = self.run_command(1.5, code, str(pid_file), name="escape")
        child = self.child_pid(pid_file)
        self.assertEqual(status["state"], "timed_out")
        self.assertFalse(alive(child))

    def test_final_burst_and_later_stage_survive_a_small_log_cap(self):
        run_dir = self.root / "burst"
        code = "print('x'*500000);print('Ran 9 tests');print('OK')"
        done = self.tool("run", "--timeout", "30", "--dir", str(run_dir), "--log-bytes", "1000", "--progress", "0",
                         "--", sys.executable, "-c", code)
        self.assertIn("Ran 9 tests", done.stdout)
        self.assertIn("OK", (run_dir / "tail.log").read_text())

    def test_running_status_shows_the_latest_stage_after_the_log_cap(self):
        run_dir = self.detached(60, "import time;print('x'*5000,flush=True);print('STAGE two',flush=True);"
                                    "time.sleep(300)", name="stage")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = json.loads(self.tool("status", str(run_dir)).stdout)
            if any("STAGE two" in line for line in status["summary"]):
                break
            time.sleep(0.3)
        else:
            self.fail("latest stage never became observable")
        self.tool("stop", str(run_dir))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Deterministic, offline evaluation of RTK (Apache-2.0 rtk-oss) output savings.

Runs representative developer commands against a synthetic fixture repository
built in a temporary directory, once raw and once as rewritten by
`rtk rewrite -- <command>`, and compares bytes, estimated tokens
(`ceil(bytes / 4)`), exit codes, key-fact retention and wall-clock time. No
model, network or Engineer service is used; RTK runs with telemetry off and a
private database under the temporary directory.

  eval_rtk_savings.py [--rtk PATH] [--runs N] [--json] [--sessions-dir DIR]
                      [--skip-path-part TEXT ...]

`--sessions-dir` additionally scans Pi session JSONL files for recorded `bash`
tool calls and reports how many `rtk rewrite` would compress. Commands are
only rewritten, never executed, and only program names are reported. Paths
matching the sensitive-path denylist (`DEFAULT_SKIPPED_PATH_PARTS`,
`ENGINEER_RTK_SKIP_PATH_PARTS`, or `--skip-path-part`) are never read.

Exit 0 when every rewritten command kept its exit code and key facts, 1
otherwise, 2 when the RTK binary is missing.
"""

import argparse
import collections
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_env  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RTK_VERSION = local_env.RTK_VERSION
DEFAULT_RTK = ROOT / f".local/tools/rtk-{RTK_VERSION}/bin/rtk"
COMMAND_TIMEOUT = 180
REWRITE_EXITS = (0, 3)
DEFAULT_SKIPPED_PATH_PARTS = ("cui", "restricted", "corpus", "librarian", "collector", "\x66\x61\x6c\x63\x6f\x6e")
SKIPPED_PATH_PART = DEFAULT_SKIPPED_PATH_PARTS[0]


def estimate_tokens(size):
    return math.ceil(size / 4)


def reduction_percent(raw, compressed):
    return 0.0 if raw == 0 else round(100.0 * (raw - compressed) / raw, 1)


def retained_facts(output, facts):
    return [fact for fact in facts if fact in output]


# ---- fixture ----------------------------------------------------------------

GO_MOD = "module example.com/fixture\n\ngo 1.21\n"
GO_PASSING_TESTS = "".join(
    f'func TestPasses{number:02d}(t *testing.T) {{ t.Log("case {number} ok") }}\n\n' for number in range(1, 31))
GO_PASS = 'package pkg\n\nimport "testing"\n\n' + GO_PASSING_TESTS
GO_TEST = GO_PASS + 'func TestSubtracts(t *testing.T) {\n\tt.Fatalf("subtract: want 1, got 2")\n}\n'
PY_PASSING_TESTS = "".join(
    f"    def test_passes_{number:02d}(self):\n        self.assertEqual({number} + 1, {number + 1})\n\n"
    for number in range(1, 31))
PY_PASS = "import unittest\n\n\nclass Passing(unittest.TestCase):\n" + PY_PASSING_TESTS.rstrip() + "\n"
PY_FAIL = ("import unittest\n\n\nclass Failing(unittest.TestCase):\n" + PY_PASSING_TESTS
           + '    def test_total_is_wrong(self):\n        self.assertEqual(41, 42, "total mismatch")\n')


def fixture_environment(temp, tool_dirs=()):
    """The environment every command runs in: private state, telemetry off."""
    home = temp / "home"
    path = os.pathsep.join([*map(str, tool_dirs), os.environ.get("PATH", "")])
    env = {
        "PATH": path,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(temp / "tmp"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "RTK_TELEMETRY_DISABLED": "1",
        "RTK_DB_PATH": str(temp / "rtk" / "history.db"),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "GOCACHE": str(temp / "go-cache"),
        "GOPATH": str(temp / "go-path"),
        "GOTOOLCHAIN": "local",
        "GOTELEMETRY": "off",
        "GOFLAGS": "-mod=mod",
        "GOPROXY": "off",
        "NO_COLOR": "1",
    }
    if os.environ.get("PYTHONPATH"):  # shared test dependencies such as pytest
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    return env


def git(repo, env, *args, date=None):
    environment = {**env}
    if date:
        environment.update({"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
    subprocess.run(["git", "-C", str(repo), *args], env=environment, check=True,
                   capture_output=True, text=True, timeout=COMMAND_TIMEOUT)


def build_fixture(repo, env):
    """A synthetic history and working tree; identical content on every run."""
    repo.mkdir(parents=True)
    git(repo, env, "init", "-q", "-b", "main")
    for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.invalid")):
        git(repo, env, "config", key, value)
    (repo / "src").mkdir()
    for number in range(1, 41):
        body = "".join(f"line {line} of module {number}: value={number * line}  # note\n"
                       for line in range(1, 31))
        (repo / "src" / f"module_{number:02d}.txt").write_text(body)
        git(repo, env, "add", "-A")
        git(repo, env, "commit", "-q", "-m", f"Add module {number} with generated notes",
            date=f"2026-01-{(number - 1) % 28 + 1:02d}T12:00:00+0000")
    for number in range(1, 9):
        path = repo / "src" / f"module_{number:02d}.txt"
        path.write_text(path.read_text().replace("value=", "total=").replace("# note", "# updated"))
    (repo / "notes.txt").write_text("untracked scratch file\n")
    (repo / "go").mkdir()
    (repo / "go/go.mod").write_text(GO_MOD)
    (repo / "go/pkg").mkdir()
    (repo / "go/pkg/pkg_test.go").write_text(GO_TEST)
    (repo / "tests").mkdir()
    (repo / "tests/test_failing.py").write_text(PY_FAIL)
    (repo / "tests/test_passing.py").write_text(PY_PASS)
    # The passing and failing Go fixtures live in sibling modules so each
    # command sees one outcome.
    (repo / "go_pass/pkg").mkdir(parents=True)
    (repo / "go_pass/go.mod").write_text(GO_MOD)
    (repo / "go_pass/pkg/pkg_test.go").write_text(GO_PASS)


class Case:
    def __init__(self, name, command, facts=(), cwd=".", needs=(), expect_exit=None):
        self.name = name
        self.command = command
        self.facts = tuple(facts)
        self.cwd = cwd
        self.needs = tuple(needs)
        self.expect_exit = expect_exit


def cases(env):
    pytest = ["pytest"]
    return [
        Case("git status", "git status", ["module_01.txt", "notes.txt"], expect_exit=0),
        Case("git log -n 30", "git log -n 30", ["Add module 40", "Add module 11"], expect_exit=0),
        Case("git diff", "git diff", ["module_01.txt", "total="], expect_exit=0),
        Case("ls -la src", "ls -la src", ["module_01.txt", "module_40.txt"], expect_exit=0),
        Case("grep -rn value src", "grep -rn 'value=' src", ["module_09.txt"], expect_exit=0),
        Case("find *.txt", "find . -name '*.txt' -not -path './.git/*'", ["module_01.txt", "notes.txt"],
             expect_exit=0),
        Case("wc -l src/*.txt", "wc -l src/*.txt", ["module_01.txt", "1200"],
             expect_exit=0),
        # RTK has no unittest filter: these run unchanged and prove the exit
        # code and the failure text are untouched.
        Case("python3 -m unittest passing", "python3 -m unittest discover -s tests -p 'test_passing.py'",
             ["OK"], expect_exit=0),
        Case("python3 -m unittest failing", "python3 -m unittest discover -s tests -p 'test_failing.py'",
             ["test_total_is_wrong", "total mismatch", "FAILED"], expect_exit=1),
        Case("pytest passing", "pytest -q tests/test_passing.py", ["30 passed"], needs=pytest,
             expect_exit=0),
        Case("pytest failing", "pytest -q tests/test_failing.py",
             ["test_total_is_wrong", "total mismatch"], needs=pytest, expect_exit=1),
        Case("go test -v passing", "go test -count=1 -v ./...", ["30 passed"], cwd="go_pass", needs=["go"],
             expect_exit=0),
        Case("go test -v failing", "go test -count=1 -v ./...", ["TestSubtracts", "subtract: want 1, got 2"],
             cwd="go", needs=["go"], expect_exit=1),
    ]


# ---- running ----------------------------------------------------------------

def run_shell(command, cwd, env):
    started = time.perf_counter()
    try:
        result = subprocess.run(["bash", "-c", command], cwd=cwd, env=env, capture_output=True,
                                timeout=COMMAND_TIMEOUT)
        code, output = result.returncode, result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        code, output = 124, b"timed out"
    return code, output, (time.perf_counter() - started) * 1000.0


def rtk_rewrite(rtk, command, env):
    """(rewritten command or None, rtk exit code). Exit 0 and 3 print a rewrite."""
    result = subprocess.run([str(rtk), "rewrite", "--", command], env=env, capture_output=True,
                            text=True, timeout=30)
    rewritten = result.stdout.rstrip("\n")
    if result.returncode in REWRITE_EXITS and rewritten and rewritten != command:
        return rewritten, result.returncode
    return None, result.returncode


def measure(command, cwd, env, runs):
    run_shell(command, cwd, env)  # untimed warm-up: caches, imports and compiles
    codes, sizes, outputs, times = set(), set(), [], []
    for _ in range(runs):
        code, output, elapsed = run_shell(command, cwd, env)
        codes.add(code)
        sizes.add(len(output))
        outputs.append(output)
        times.append(elapsed)
    return outputs[-1], codes, statistics.median(times), sizes


def evaluate_case(case, rtk, repo, env, runs):
    missing = [tool for tool in case.needs if not shutil.which(tool, path=env["PATH"])]
    result = {"name": case.name, "command": case.command}
    if missing:
        result.update(status="skipped", reason=f"missing {', '.join(missing)}")
        return result
    cwd = repo / case.cwd
    rewritten, rewrite_exit = rtk_rewrite(rtk, case.command, env)
    raw_output, raw_codes, raw_ms, _ = measure(case.command, cwd, env, runs)
    raw_code = max(raw_codes)
    result.update(rewritten=rewritten, rewrite_exit=rewrite_exit, raw_exit=raw_code,
                  raw_bytes=len(raw_output), raw_tokens=estimate_tokens(len(raw_output)),
                  raw_ms=round(raw_ms, 1))
    expected_exit = case.expect_exit is None or raw_code == case.expect_exit
    if rewritten is None:
        # Unfiltered commands run as written; the fixture must still behave.
        missing_facts = [fact for fact in case.facts if fact not in raw_output.decode("utf-8", "replace")]
        result.update(status="pass-through", rtk_exit=raw_code, rtk_bytes=len(raw_output),
                      rtk_tokens=estimate_tokens(len(raw_output)), rtk_ms=round(raw_ms, 1),
                      reduction_pct=0.0, exit_preserved=len(raw_codes) == 1 and expected_exit,
                      facts_retained=not missing_facts, missing_facts=missing_facts)
        return result
    rtk_output, rtk_codes, rtk_ms, _ = measure(rewritten, cwd, env, runs)
    rtk_code = max(rtk_codes)
    text = rtk_output.decode("utf-8", "replace")
    missing_facts = [fact for fact in case.facts if fact not in text]
    exit_preserved = len(raw_codes) == 1 and len(rtk_codes) == 1 and raw_code == rtk_code and expected_exit
    result.update(
        status="rewritten", rtk_exit=rtk_code, rtk_bytes=len(rtk_output),
        rtk_tokens=estimate_tokens(len(rtk_output)), rtk_ms=round(rtk_ms, 1),
        reduction_pct=reduction_percent(len(raw_output), len(rtk_output)),
        overhead_ms=round(rtk_ms - raw_ms, 1), exit_preserved=exit_preserved,
        facts_retained=not missing_facts, missing_facts=missing_facts)
    return result


def summarize(results):
    ran = [item for item in results if item["status"] != "skipped"]
    rewritten = [item for item in ran if item["status"] == "rewritten"]
    raw = sum(item["raw_bytes"] for item in ran)
    compressed = sum(item["rtk_bytes"] for item in ran)
    raw_rewritten = sum(item["raw_bytes"] for item in rewritten)
    compressed_rewritten = sum(item["rtk_bytes"] for item in rewritten)
    return {
        "cases": len(results),
        "ran": len(ran),
        "skipped": len(results) - len(ran),
        "rewritten": len(rewritten),
        "pass_through": len(ran) - len(rewritten),
        "raw_bytes": raw,
        "rtk_bytes": compressed,
        "raw_tokens": sum(item["raw_tokens"] for item in ran),
        "rtk_tokens": sum(item["rtk_tokens"] for item in ran),
        "reduction_pct": reduction_percent(raw, compressed),
        "rewritten_reduction_pct": reduction_percent(raw_rewritten, compressed_rewritten),
        "exit_codes_preserved": all(item["exit_preserved"] for item in ran),
        "key_facts_retained": all(item["facts_retained"] for item in ran),
    }


def rtk_version(rtk, env):
    result = subprocess.run([str(rtk), "--version"], env=env, capture_output=True, text=True, timeout=30)
    return result.stdout.strip()


def optional_tool_dirs():
    """This checkout's Go toolchain when bootstrapped; pytest and git come from PATH."""
    return [path for path in sorted((ROOT / ".local/tools").glob("go-*/bin")) if path.is_dir()]


def run_suite(rtk, runs=3, tool_dirs=None):
    tool_dirs = optional_tool_dirs() if tool_dirs is None else tool_dirs
    with tempfile.TemporaryDirectory(prefix="rtk-eval-", dir=os.environ.get("TMPDIR")) as directory:
        temp = Path(directory)
        for name in ("home", "tmp", "rtk"):
            (temp / name).mkdir()
        env = fixture_environment(temp, [Path(rtk).parent, *tool_dirs])
        repo = temp / "repo"
        build_fixture(repo, env)
        results = [evaluate_case(case, rtk, repo, env, runs) for case in cases(env)]
        return {"rtk": rtk_version(rtk, env), "runs": runs, "results": results,
                "summary": summarize(results)}


# ---- recorded sessions ------------------------------------------------------

def skipped_path_parts(extra=()):
    env_parts = [part.strip().lower() for part in os.environ.get("ENGINEER_RTK_SKIP_PATH_PARTS", "").split(",")
                 if part.strip()]
    caller_parts = [str(part).strip().lower() for part in (extra or ()) if str(part).strip()]
    return tuple(dict.fromkeys([*DEFAULT_SKIPPED_PATH_PARTS, *env_parts, *caller_parts]))


def matching_skipped_part(path, skip_parts=()):
    lowered = str(path).lower()
    return next((part for part in skipped_path_parts(skip_parts) if part in lowered), None)


def skipped_path(path, skip_parts=()):
    return matching_skipped_part(path, skip_parts) is not None


def session_files(root, skip_parts=()):
    """JSONL files under root, never entering a path matching the sensitive-path denylist."""
    root = Path(root)
    matched = matching_skipped_part(root, skip_parts)
    if matched is not None:
        raise ValueError(f"refusing to scan a {matched!r} session directory: {root}")
    files = []
    for current, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(d for d in directories if not skipped_path(d, skip_parts))
        files.extend(Path(current, name) for name in sorted(names)
                     if name.endswith(".jsonl") and not skipped_path(name, skip_parts))
    return files


def bash_commands(path):
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        if '"bash"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "toolCall" and block.get("name") == "bash":
                command = (block.get("arguments") or {}).get("command")
                if isinstance(command, str) and command.strip():
                    yield command


def rewritten_program(rewritten):
    """The command RTK took over, e.g. "git" for "cd x && rtk git status"."""
    words = rewritten.split()
    for index, word in enumerate(words[:-1]):
        if Path(word).name == "rtk":
            return words[index + 1].rstrip(";&|")
    return ""


def scan_sessions(rtk, sessions_dir, limit=0, skip_parts=()):
    with tempfile.TemporaryDirectory(prefix="rtk-eval-sessions-", dir=os.environ.get("TMPDIR")) as directory:
        temp = Path(directory)
        for name in ("home", "tmp", "rtk"):
            (temp / name).mkdir()
        env = fixture_environment(temp, [Path(rtk).parent])
        files = session_files(sessions_dir, skip_parts=skip_parts)
        total = eligible = 0
        by_program = collections.Counter()
        seen = {}
        for path in files:
            for command in bash_commands(path):
                if limit and total >= limit:
                    break
                total += 1
                if command not in seen:
                    seen[command] = rtk_rewrite(rtk, command, env)[0]
                if seen[command]:
                    eligible += 1
                    by_program[rewritten_program(seen[command])] += 1
        return {
            "files": len(files),
            "bash_calls": total,
            "eligible": eligible,
            "eligible_pct": reduction_percent(total, total - eligible) if total else 0.0,
            "top_programs": by_program.most_common(10),
        }


# ---- output -----------------------------------------------------------------

def render(report):
    lines = [f"{report['rtk']} (Apache-2.0 rtk-oss), {report['runs']} run(s) per command, tokens = ceil(bytes/4)", ""]
    header = f"{'case':36} {'raw B':>8} {'rtk B':>8} {'raw tok':>8} {'rtk tok':>8} {'saved':>7} {'+ms':>7} {'exit':>9} facts"
    lines += [header, "-" * len(header)]
    for item in report["results"]:
        if item["status"] == "skipped":
            lines.append(f"{item['name']:36} skipped ({item['reason']})")
            continue
        exit_text = f"{item['raw_exit']}={item['rtk_exit']}" if item["exit_preserved"] else f"{item['raw_exit']}!={item['rtk_exit']}"
        facts = "ok" if item["facts_retained"] else "MISSING " + ", ".join(item["missing_facts"])
        mode = "" if item["status"] == "rewritten" else " (pass-through)"
        overhead = f"{item.get('overhead_ms', 0.0):7.1f}"
        lines.append(f"{item['name'][:36]:36} {item['raw_bytes']:8d} {item['rtk_bytes']:8d} "
                     f"{item['raw_tokens']:8d} {item['rtk_tokens']:8d} {item['reduction_pct']:6.1f}% "
                     f"{overhead} {exit_text:>9} {facts}{mode}")
    summary = report["summary"]
    lines += ["", f"total: {summary['raw_bytes']} -> {summary['rtk_bytes']} bytes "
                  f"({summary['raw_tokens']} -> {summary['rtk_tokens']} tokens), "
                  f"{summary['reduction_pct']}% saved overall, "
                  f"{summary['rewritten_reduction_pct']}% on the {summary['rewritten']} rewritten command(s)",
              f"exit codes preserved: {summary['exit_codes_preserved']}; "
              f"key facts retained: {summary['key_facts_retained']}"]
    sessions = report.get("sessions")
    if sessions:
        lines += ["", f"sessions: {sessions['bash_calls']} bash call(s) in {sessions['files']} file(s); "
                      f"{sessions['eligible']} ({sessions['eligible_pct']}%) eligible for rtk rewrite",
                  "top programs: " + ", ".join(f"{name} {count}" for name, count in sessions["top_programs"])]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--rtk", type=Path, default=None, help=f"rtk-oss binary (default {DEFAULT_RTK} or PATH)")
    parser.add_argument("--runs", type=int, default=3, help="timed runs per command (median reported)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--sessions-dir", type=Path, help="scan Pi session JSONL for rtk-eligible bash calls")
    parser.add_argument("--sessions-limit", type=int, default=0, help="stop after N bash calls (0 = all)")
    parser.add_argument("--skip-path-part", action="append", default=[], metavar="TEXT",
                        help="additional case-insensitive path substring to skip when scanning sessions (repeatable)")
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    rtk = args.rtk or (DEFAULT_RTK if DEFAULT_RTK.is_file() else None)
    if rtk is None and shutil.which("rtk"):
        rtk = Path(shutil.which("rtk"))
    if rtk is None or not os.access(rtk, os.X_OK):
        print(f"ERROR: rtk-oss {RTK_VERSION} not found; run scripts/bootstrap-toolchains.sh or pass --rtk",
              file=sys.stderr)
        return 2
    try:
        report = run_suite(rtk.resolve(), args.runs)
        if args.sessions_dir:
            report["sessions"] = scan_sessions(rtk.resolve(), args.sessions_dir, args.sessions_limit,
                                               skip_parts=args.skip_path_part)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else render(report))
    summary = report["summary"]
    return 0 if summary["exit_codes_preserved"] and summary["key_facts_retained"] and summary["rewritten"] else 1


if __name__ == "__main__":
    sys.exit(main())

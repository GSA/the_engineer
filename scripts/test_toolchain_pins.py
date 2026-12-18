#!/usr/bin/env python3
"""Tests that every toolchain pin lives in scripts/toolchain.env and nowhere else."""

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

import local_env
import upgrade

ROOT = Path(__file__).resolve().parent.parent
PIN_FILE = ROOT / "scripts/toolchain.env"
KEYS = ("GO", "BUN", "GH", "JQ", "RTK", "RUFF")
# Files that used to carry a copy of a pin, plus docs that must point at the pin file instead.
READERS = ("scripts/bootstrap-toolchains.sh", "scripts/build.sh", "scripts/local_env.py", "scripts/env_core.py",
           "scripts/eval_rtk_savings.py", "scripts/upgrade.py", "context/tools.md",
           "docs/advanced.md", "dist/README.md", "CONTRIBUTING.md")


def bash_pins():
    """The pins as a shell sees them after `source scripts/toolchain.env`."""
    out = subprocess.run(["bash", "-c", f"set -a; . '{PIN_FILE}'; env"], text=True,
                         capture_output=True, check=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if re.match(r"[A-Z0-9_]+=", line))


class PinFileTests(unittest.TestCase):
    def test_pin_file_defines_every_version_and_each_download_checksum(self):
        pins = local_env.toolchain_pins()
        for tool in KEYS:
            self.assertRegex(pins[f"{tool}_VERSION"], r"^\d+\.\d+\.\d+$")
        for tool in set(KEYS) - {"BUN"}:
            self.assertRegex(pins[f"{tool}_SHA256"], r"^[0-9a-f]{64}$")

    def test_python_and_bash_read_the_same_values(self):
        shell = bash_pins()
        self.assertEqual({k: shell[k] for k in local_env.toolchain_pins()}, local_env.toolchain_pins())

    def test_python_constants_follow_the_pin_file(self):
        pins = local_env.toolchain_pins()
        self.assertEqual(local_env.GH_VERSION, pins["GH_VERSION"])
        self.assertEqual(local_env.JQ_VERSION, pins["JQ_VERSION"])
        self.assertEqual(local_env.RTK_VERSION, pins["RTK_VERSION"])
        self.assertEqual(local_env.RUFF_VERSION, pins["RUFF_VERSION"])
        self.assertEqual(local_env.BUN_VERSION, pins["BUN_VERSION"])

    def test_no_other_file_repeats_a_pinned_value(self):
        pins = local_env.toolchain_pins()
        for relative in READERS:
            text = (ROOT / relative).read_text()
            for key, value in pins.items():
                with self.subTest(file=relative, pin=key):
                    self.assertFalse(value in text, f"{relative} repeats {key}")

    def test_retired_bun_pin_is_gone_from_current_files(self):
        for relative in READERS + ("README.md", "docs/release/1.0-readiness.md"):
            self.assertNotIn("1.3.14", (ROOT / relative).read_text(), relative)

    def test_ci_bun_matches_the_pin_file(self):
        match = re.search(r'bun-version: "([^"]+)"', (ROOT / ".github/workflows/ci.yml").read_text())
        self.assertEqual(match.group(1), local_env.toolchain_pins()["BUN_VERSION"])

    def test_upgrade_pins_only_cover_code_files(self):
        sources = {relative for group in upgrade.PIN_SOURCES.values() for relative, _ in group}
        self.assertFalse({s for s in sources if s.endswith(".md")}, sources)

    def test_eval_uses_the_same_rtk_pin(self):
        import eval_rtk_savings
        self.assertEqual(eval_rtk_savings.RTK_VERSION, local_env.RTK_VERSION)


@unittest.skipUnless(shutil.which("npm") and os.uname().machine == "x86_64", "needs Linux x86_64 and npm")
class BootstrapChecksumTests(unittest.TestCase):
    def test_a_download_that_fails_its_checksum_installs_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "checkout"
            (checkout / "scripts").mkdir(parents=True)
            for name in ("bootstrap-toolchains.sh", "toolchain.env"):
                shutil.copy(ROOT / "scripts" / name, checkout / "scripts" / name)
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            curl = bin_dir / "curl"
            curl.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done\n'
                            'echo not-the-release > "$out"\n')
            curl.chmod(curl.stat().st_mode | stat.S_IXUSR)
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
            result = subprocess.run(["bash", "scripts/bootstrap-toolchains.sh"], cwd=checkout, env=env,
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("FAILED", result.stdout + result.stderr)
            self.assertEqual(list((checkout / ".local/downloads").iterdir()), [])
            self.assertEqual(list((checkout / ".local/tools").iterdir()), [])


if __name__ == "__main__":
    unittest.main()

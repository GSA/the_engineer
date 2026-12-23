"""Fail when a value this repository copies from an upstream pin has drifted."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_env

SUPERPOWERS = local_env.ROOT / "superpowers"
EXTENSION = Path(__file__).resolve().parent / "pi-extensions/forge-workspace"


def quoted_constant(source, name):
    match = re.search(rf'\b{name}\s*=\s*"([^"\n]+)"', source)
    return match.group(1) if match else None


class ExtensionConstantsTests(unittest.TestCase):
    """The TypeScript extension cannot import local_env, so its one constants file must match it."""

    def test_extension_constants_match_local_env(self):
        source = (EXTENSION / "constants.ts").read_text()
        self.assertEqual(quoted_constant(source, "USAI_DEFAULT_BASE_URL"), local_env.USAI_BASE_URL)
        self.assertEqual(quoted_constant(source, "ARGON_MODEL"), local_env.ARGON_MODEL)


REQUIRE_ENV = "ENGINEER_REQUIRE_SUPERPOWERS"


def superpowers_required(environ=os.environ):
    """CI (or an explicit opt-in) must run the Superpowers checks, never skip them."""
    return bool(environ.get(REQUIRE_ENV) or environ.get("GITHUB_ACTIONS"))


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def pinned_revision(root=local_env.ROOT):
    """The superpowers gitlink this checkout records."""
    entry = _git(root, "ls-files", "-s", "--", "superpowers")
    fields = entry.split() if entry else []
    return fields[1] if len(fields) > 1 and fields[0] == "160000" else None


def marker_problems(superpowers, extension):
    upstream = quoted_constant((superpowers / ".pi/extensions/superpowers.ts").read_text(), "BOOTSTRAP_MARKER")
    ours = quoted_constant((extension / "superpowers.ts").read_text(), "BOOTSTRAP_MARKER")
    if not upstream or not ours:
        return [f"bootstrap marker not found (upstream={upstream!r}, ours={ours!r})"]
    return [] if ours == upstream else [f"bootstrap marker differs: ours {ours!r}, upstream {upstream!r}"]


def override_names(extension):
    block = re.search(r"SKILL_OVERRIDES[^{]*\{(.*?)\n\};", (extension / "index.ts").read_text(), re.S)
    return re.findall(r'^\s*"?([\w-]+)"?:', block.group(1), re.M) if block else []


def override_problems(superpowers, extension):
    names = override_names(extension)
    if not names:
        return ["no skill overrides found in SKILL_OVERRIDES"]
    problems = []
    for name in names:
        skill = superpowers / "skills" / name / "SKILL.md"
        if not skill.is_file():
            problems.append(f"overridden skill {name} is missing upstream")
        elif not re.search(rf"(?m)^name:\s*{re.escape(name)}\s*$", skill.read_text()):
            problems.append(f"overridden skill {name} no longer carries that frontmatter name")
    return problems


# Resolve against the checkout holding these tests, not the live runtime root, so
# upgrade candidates are compared with their own pinned Superpowers. Locally the
# submodule is optional and these skip; CI requires it at its exact pin.
class SuperpowersDriftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (SUPERPOWERS / "skills").is_dir():
            if superpowers_required():
                raise AssertionError("superpowers submodule not checked out but required (CI initializes it)")
            raise unittest.SkipTest("superpowers submodule not checked out")
        if superpowers_required():
            pin = pinned_revision()
            if not pin:
                raise AssertionError("superpowers is not a recorded gitlink in this checkout")
            if _git(SUPERPOWERS, "rev-parse", "HEAD") != pin:
                raise AssertionError(f"superpowers is not at its pinned revision {pin}")

    def test_bootstrap_marker_matches_pinned_superpowers(self):
        self.assertEqual(marker_problems(SUPERPOWERS, EXTENSION), [])

    def test_overridden_skills_still_exist_under_their_names(self):
        self.assertEqual(override_problems(SUPERPOWERS, EXTENSION), [])


class DriftDetectionTests(unittest.TestCase):
    """The checks fail on incompatible copies; built in a temp dir, never committed."""

    def make(self, marker="m1", skills=None):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        upstream, ext = tmp / "up", tmp / "ext"
        (upstream / ".pi/extensions").mkdir(parents=True)
        ext.mkdir()
        (upstream / ".pi/extensions/superpowers.ts").write_text(f'const BOOTSTRAP_MARKER = "{marker}";')
        (ext / "superpowers.ts").write_text('export const BOOTSTRAP_MARKER = "m1";')
        (ext / "index.ts").write_text('const SKILL_OVERRIDES: Record<string, string> = {\n\ta: A,\n\t"b-c": B,\n};\n')
        for name, text in (skills if skills is not None else {"a": "name: a", "b-c": "name: b-c"}).items():
            (upstream / "skills" / name).mkdir(parents=True)
            (upstream / "skills" / name / "SKILL.md").write_text(f"---\n{text}\n---\n")
        return upstream, ext

    def test_matching_copy_passes(self):
        upstream, ext = self.make()
        self.assertEqual(marker_problems(upstream, ext) + override_problems(upstream, ext), [])

    def test_changed_upstream_marker_fails(self):
        self.assertTrue(marker_problems(*self.make(marker="m2")))

    def test_missing_or_renamed_skill_fails(self):
        self.assertTrue(override_problems(*self.make(skills={"a": "name: a"})))
        self.assertTrue(override_problems(*self.make(skills={"a": "name: a", "b-c": "name: other"})))

    def test_empty_override_table_fails_instead_of_passing_vacuously(self):
        upstream, ext = self.make()
        (ext / "index.ts").write_text("const SKILL_OVERRIDES: Record<string, string> = {\n};\n")
        self.assertTrue(override_problems(upstream, ext))

    def test_ci_requires_the_checkout(self):
        self.assertTrue(superpowers_required({"GITHUB_ACTIONS": "true"}))
        self.assertTrue(superpowers_required({REQUIRE_ENV: "1"}))
        self.assertFalse(superpowers_required({}))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Before/after eval for private workspace scratch directories (the_engineer#2g7x).

Two simulated Forge workspaces each write a synthetic PR body to `pr.md` and then
read it back, in sequence.

- before: both use one shared scratch directory (stand-in for `/tmp`), as every
  workspace did; the first workspace reads the second one's body.
- after: each uses the `TMPDIR` that `local_env.workspace_tmp_environment` gives
  its runtime session key; each reads its own body.

Usage: python3 scripts/eval_workspace_tmp.py [--json]
"""

import argparse
import json
from pathlib import Path
import sys
import tempfile

import local_env

WORKSPACES = {"aaaa1111_s1": "synthetic body for workspace A", "bbbb2222_s1": "synthetic body for workspace B"}


def run(scratch_for):
    """Each workspace writes in turn, then each reads back; returns what each read."""
    for key, body in WORKSPACES.items():
        (scratch_for(key) / "pr.md").write_text(body)
    return {key: (scratch_for(key) / "pr.md").read_text() for key in WORKSPACES}


def evaluate(root):
    root = Path(root)
    shared = root / "shared-tmp"
    shared.mkdir()
    before = run(lambda key: shared)
    state_tmp = root / "state-tmp"
    after = run(lambda key: Path(local_env.workspace_tmp_environment(state_tmp, key)["TMPDIR"]))
    return {name: {key: read == WORKSPACES[key] for key, read in reads.items()}
            for name, reads in (("before", before), ("after", after))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print machine-readable results")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="workspace-tmp-eval-") as root:
        result = evaluate(root)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for name, reads in result.items():
            own = sum(reads.values())
            print(f"{name}: {own}/{len(reads)} workspaces read their own pr.md")
    return 0 if all(result["after"].values()) and not all(result["before"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())

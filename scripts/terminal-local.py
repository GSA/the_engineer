#!/usr/bin/env python3
"""Open persistent standalone terminals without touching Forge's tmux server."""

import argparse
import sys

from local_env import exec_launcher, terminal_launch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    opening = actions.add_parser("open", help="create or reattach a persistent session")
    opening.add_argument("name", nargs="?", default="engineer")
    actions.add_parser("list", help="list this workspace's standalone sessions")
    stopping = actions.add_parser("stop", help="terminate exactly one named session and its processes")
    stopping.add_argument("name")
    args = parser.parse_args(sys.argv[1:] or ["open"])
    if args.action == "open" and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("open requires an interactive terminal")
    exec_launcher(terminal_launch, args.action, getattr(args, "name", "engineer"))


if __name__ == "__main__":
    sys.exit(main())

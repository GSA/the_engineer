#!/usr/bin/python3
"""Run GitHub CLI with Forge's isolated login profile, without inherited tokens."""

import sys

from local_env import exec_launcher, github_cli_launch

exec_launcher(github_cli_launch, sys.argv[1:])

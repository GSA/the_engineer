#!/usr/bin/env python3
"""Launch the private Pi profile, with USAi credentials only in its process."""

import sys

from local_env import exec_launcher, pi_launch

exec_launcher(pi_launch, sys.argv[1:])

"""Test helper: one fixture for a private STATE and HOME under the checkout's ignored .local/."""

import os
from pathlib import Path
import pwd
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import local_env
import local_state


def private_environment(case, *, prefix="engineer-test-", state="environment", home="home", homes=()):
    """Point `local_env.STATE` and every home lookup at a scratch tree removed after `case`.

    Patches STATE, the HOME variable (so `Path.home()` follows) and `pwd.getpwuid`.
    Each object in `homes` also gets its `HOME` attribute set. Returns `root`, `state` and
    `home`; only `home` is created. Patches stop through `case.addCleanup`.
    """
    temporary = tempfile.TemporaryDirectory(prefix=prefix, dir=local_state.state_parent())
    case.addCleanup(temporary.cleanup)
    root = Path(temporary.name)
    paths = SimpleNamespace(root=root, state=root / state, home=root / home)
    paths.home.mkdir(parents=True)
    patches = [
        patch.object(local_env, "STATE", paths.state),
        patch.dict(os.environ, {"HOME": str(paths.home)}),
        patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(paths.home))),
        *(patch.object(owner, "HOME", paths.home) for owner in homes),
    ]
    for item in patches:
        item.start()
        case.addCleanup(item.stop)
    return paths

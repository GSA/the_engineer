"""Private (0600) file writes shared by the `scripts/` tools.

Exclusive create (`O_EXCL`) never overwrites. Atomic write goes through a
same-directory temporary file (always 0600) and `fsync`, then replaces the
destination, or links it so an existing destination is kept. Callers pass
text (written as UTF-8) or bytes. The installed `engineer_context` package
cannot import `scripts/` and keeps its own writer.
"""

import os
from pathlib import Path
import subprocess
import tempfile

MODE = 0o600


def _as_bytes(data):
    return data.encode("utf-8") if isinstance(data, str) else data


def write_exclusive(path, data):
    """Create `path` as 0600; raise FileExistsError if it exists (a symlink counts)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, MODE)
    with os.fdopen(fd, "wb") as handle:
        handle.write(_as_bytes(data))


def atomic_write(path, data, *, replace=True):
    """Write `path` as 0600 through a temporary file.

    `replace=False` raises FileExistsError instead of overwriting.
    """
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_as_bytes(data))
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _git(probe, *args):
    return subprocess.run(["git", "-C", str(probe), *args], capture_output=True, text=True)


def git_would_track(directory):
    """True when `directory` lies inside a Git checkout that does not ignore it.

    The path is resolved first (relative segments and symlinks), so the answer
    is about where a write would really land. A path outside any checkout is
    not tracked. Any other Git failure raises RuntimeError rather than passing.
    """
    target = Path(directory).resolve()
    probe = target
    while not probe.exists():
        probe = probe.parent
    if not probe.is_dir():
        probe = probe.parent
    inside = _git(probe, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        if "not a git repository" in inside.stderr:
            return False
        if inside.returncode == 0:  # inside .git or a bare repository
            return False
        raise RuntimeError(f"git could not inspect {probe}: {inside.stderr.strip()}")
    result = _git(probe, "check-ignore", "-q", "--no-index", str(target))
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git check-ignore failed for {target}: {result.stderr.strip()}")
    return result.returncode == 1


def require_untracked(directory, error_cls=RuntimeError, suffix=""):
    """Raise `error_cls` if `directory` lies inside a Git checkout that would track it."""
    if git_would_track(directory):
        message = f"{directory} is inside a Git checkout and not ignored by Git"
        raise error_cls(f"{message}; {suffix}" if suffix else message)


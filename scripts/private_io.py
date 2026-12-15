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


def git_would_track(directory):
    """True when `directory` lies inside a Git checkout that does not ignore it."""
    probe = Path(directory)
    while not probe.exists():
        probe = probe.parent
    result = subprocess.run(
        ["git", "-C", str(probe), "check-ignore", "-q", "--no-index", str(directory)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return result.returncode == 1

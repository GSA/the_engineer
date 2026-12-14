"""Windows desktop shortcuts for Engineer (WSL on Windows only).

Each shortcut starts ``wsl.exe`` and runs ``engineer launch ACTION`` in the chosen Ubuntu.
The shortcut files themselves are written by ``windows/shortcuts.ps1``, which Pocket Engineer
(GSA/pocket-engineer) owns and Engineer vendors (see ``windows/shortcuts.source``).
No shortcut holds a key or any other secret; the key is only typed at the hidden prompt.
"""

import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = "windows/shortcuts.ps1"
# The prefix keeps these names apart from Pocket Engineer's ("Pi (AI assistant)", ...), so both can be installed.
SHORTCUT_PREFIX = "Engineer"
WSL_EXE = r"%SystemRoot%\System32\wsl.exe"
POWERSHELL_FALLBACK = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
# (action, label, shell32.dll icon index, needs the Copilot choice)
FIXED = (
    ("install", "Install or repair", 162, False),
    ("start", "Start", 137, False),
    ("stop", "Stop", 27, False),
)
ASSISTANTS = (
    ("pi", "Pi on USAi", 12, False),
    ("copilot", "Copilot on USAi", 12, True),
    ("key", "Update USAi key", 47, False),
)
# Every dashboard Engineer can run, so a shortcut for one that is no longer installed is removed.
ALL_LINKS = (("forge", "Forge"), ("kata", "Kata"), ("roborev", "roborev"), ("agentsview", "AgentsView"))
OPEN_PREFIX = "open-"
OPEN_ICON = 13


def shortcut_name(label):
    return f"{SHORTCUT_PREFIX} - {label}"


def open_action(key):
    return OPEN_PREFIX + key


def actions():
    """Every action ``engineer launch`` accepts."""
    return ([action for action, *_ in FIXED] + [open_action(key) for key, _ in ALL_LINKS]
            + [action for action, *_ in ASSISTANTS])


def wsl_quote(text):
    return f'"{text}"' if any(ch.isspace() for ch in text) else text


def plan(*, distro, launcher, links, copilot, previous=()):
    """The shortcuts to write and to remove, as the JSON ``windows/shortcuts.ps1`` reads."""
    def item(action, label, icon):
        return {"name": shortcut_name(label), "target": WSL_EXE, "icon": icon,
                "arguments": f"{f'-d {distro} ' if distro else ''}--cd ~ --exec {wsl_quote(str(launcher))} launch {action}"}

    add = [item(action, label, icon) for action, label, icon, _ in FIXED]
    add += [item(open_action(key), f"Open {name}", OPEN_ICON) for key, name, _ in links]
    add += [item(action, label, icon) for action, label, icon, needs_copilot in ASSISTANTS
            if copilot or not needs_copilot]
    wanted = {entry["name"] for entry in add}
    known = [shortcut_name(label) for _, label, _, _ in FIXED + ASSISTANTS]
    known += [shortcut_name(f"Open {name}") for _, name in ALL_LINKS]
    return {"add": add, "remove": sorted((set(known) | set(previous)) - wanted)}


def is_wsl():
    return bool(os.environ.get("WSL_DISTRO_NAME")) and "microsoft" in platform.release().lower()


def is_file(path):
    return Path(path).is_file()


def find_powershell():
    found = shutil.which("powershell.exe")
    if found:
        return found
    if is_file(POWERSHELL_FALLBACK):
        return str(POWERSHELL_FALLBACK)
    raise RuntimeError("Windows PowerShell was not found from Ubuntu, so no desktop shortcuts were changed")


def to_windows_path(path):
    result = subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, check=False)
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(f"could not turn {path} into a Windows path")
    return result.stdout.strip()


def sync(shortcuts, *, folder=None, run=subprocess.run):
    """Create or refresh the planned shortcuts and remove the others (safe to repeat)."""
    if not is_wsl():
        raise RuntimeError("desktop shortcuts need Ubuntu on WSL on Windows")
    powershell = find_powershell()
    with tempfile.TemporaryDirectory(prefix="engineer-shortcuts-") as directory:
        spec = Path(directory) / "shortcuts.json"
        spec.write_text(json.dumps(shortcuts), encoding="ascii")
        command = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   to_windows_path(ROOT / SCRIPT), "-Spec", to_windows_path(spec)]
        if folder:
            command += ["-Folder", folder]
        result = run(command, cwd="/mnt/c" if Path("/mnt/c").is_dir() else None,
                     capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise RuntimeError("could not update the desktop shortcuts: " + (detail[0] if detail else "PowerShell failed"))


def open_url(url, *, run=subprocess.run):
    """Open ``url`` in the Windows default browser."""
    result = run([find_powershell(), "-NoProfile", "-NonInteractive", "-Command", "Start-Process", url],
                 capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise RuntimeError(f"Windows could not open {url} ({detail[0] if detail else 'no details'}); "
                           "open it in your browser by hand")


def port_open(url, timeout=1.0):
    parts = urlsplit(url)
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout=timeout):
            return True
    except OSError:
        return False

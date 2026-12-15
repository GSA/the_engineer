"""Load a hyphenated sibling script (for example `tool-health.py`) as a module.

Underscore modules (`local_env`, `preflight`, `private_io`) are plain imports.
Hyphenated script names cannot be imported, so every caller uses this helper.
A script loads once and is cached under its underscore name.
"""

import importlib.util
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent


def load_script(filename):
    """Return the module for `scripts/<filename>` (or an absolute path), loading it once."""
    path = Path(filename)
    if not path.is_absolute():
        path = HERE / path
    name = path.stem.replace("-", "_")
    if name in sys.modules:
        return sys.modules[name]
    if not path.is_file():
        raise FileNotFoundError(f"Missing script: {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module

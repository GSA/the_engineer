#!/usr/bin/env python3
"""Manage the persistent, workspace-local engineering environment."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import types

if str(Path(__file__).resolve().parent) not in sys.path:  # loaded by path from elsewhere
    sys.path.insert(0, str(Path(__file__).resolve().parent))
# This file is the CLI and the compatibility facade. The code lives in focused modules; each is
# imported under its own name except `accept` and `librarian_binding`, whose names are also
# functions that `local_env` has always exported.
import accept as acceptance  # noqa: E402
import env_core  # noqa: E402
import env_setup  # noqa: E402
import handoff  # noqa: E402
import librarian_binding as librarian  # noqa: E402
import pi_launchers  # noqa: E402
import repo_setup  # noqa: E402
import services  # noqa: E402
import usai  # noqa: E402

_MODULES = (env_core, usai, librarian, env_setup, pi_launchers, services, acceptance, handoff, repo_setup)


def _exported(module):
    """Names `module` defines itself, not the modules and the functions or classes it imports."""
    return {name: value for name, value in vars(module).items()
            if not name.startswith("__") and not isinstance(value, types.ModuleType)
            and (not isinstance(value, (types.FunctionType, type))
                 or value.__module__ == module.__name__)}


_OWNERS = {name: module for module in _MODULES for name in _exported(module)}


def __getattr__(name):
    """Serve every name the modules define, so `import local_env` and `from local_env import x` work."""
    try:
        return getattr(_OWNERS[name], name)
    except KeyError:
        raise AttributeError(f"module 'local_env' has no attribute {name!r}") from None


class _Guard(types.ModuleType):
    """Assigning or patching a moved name here would only shadow it for callers of `local_env`."""

    def __setattr__(self, name, value):
        if name in _OWNERS:
            raise AttributeError(f"patch {name} on {_OWNERS[name].__name__}, the module that defines it")
        super().__setattr__(name, value)


if __name__ in sys.modules:  # a module loaded by path (dist/install.py) is not registered
    sys.modules[__name__].__class__ = _Guard


def librarian_options(parser, default_help, *, root_first=False):
    """The Librarian binding options of ``setup`` (root after the reader) and ``configure-librarian``."""
    def root():
        parser.add_argument("--librarian-root", type=Path, required=root_first)

    if root_first:
        root()
    parser.add_argument("--librarian-executable", type=Path)
    parser.add_argument("--librarian-reader", type=Path)
    if not root_first:
        root()
    parser.add_argument("--librarian-selection", type=Path)
    parser.add_argument("--librarian-mcp-name", help=default_help)


def setup_options(parser):
    parser.add_argument("--librarian-corpus", "--corpus", dest="corpus", type=Path,
                        help="optional legacy Librarian corpus checkout; omit to install without Librarian")
    parser.add_argument("--forge-binary", type=Path,
                        help="Forge executable; omitted, a rerun keeps the saved one and a fresh install "
                             "has no Forge, Kata or roborev")
    parser.add_argument("--without-dev-tools", action="store_true",
                        help="remove Forge, Kata and roborev from Pi's settings and the saved environment")
    librarian_options(parser, f"Librarian MCP server name (default: {librarian.DEFAULT_LIBRARIAN_MCP_SERVER}, "
                              "or preserve existing)")


def accept_options(parser):
    parser.add_argument("--repo", type=Path, action="append", default=[],
                        help="also require Forge registration and roborev hooks (repeatable)")


def policy_options(parser):
    parser.add_argument("--cwd", type=Path, default=Path.cwd())


def handoff_options(parser):
    parser.add_argument("workspace", help="Forge workspace ID")
    parser.add_argument("--commit", help="commit whose review to check (default: worktree HEAD)")


def key_options(parser):
    parser.add_argument("--private-only", action="store_true",
                        help="do not link/change existing global Pi credentials")


def tracking_options(parser):
    parser.add_argument("--copilot-dir", type=Path, required=True)
    parser.add_argument("--pi-dir", type=Path, action="append", required=True)
    parser.add_argument("--archive-content", choices=("usage", "transcripts", "full"), required=True)


def roborev_install_options(parser):
    parser.add_argument("--binary", type=Path, help="select an existing native roborev executable")


def roborev_run_options(parser):
    parser.add_argument("--node-executable", type=Path, required=True)


def forge_run_options(parser):
    parser.add_argument("--node-executable", type=Path)


def catalog_options(parser):
    parser.add_argument("--base-url", required=True)


def provider_options(parser):
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--review-model", help="optional opposite-family USAi model for roborev reviews")
    parser.add_argument("--api", required=True,
                        choices=("openai-completions", "openai-responses", "anthropic-messages"))


def path_options(parser):
    parser.add_argument("path", type=Path)


def init_repo_options(parser):
    parser.add_argument("path", type=Path)
    parser.add_argument("--project", help="Kata project name (default: the repository directory name)")
    parser.add_argument("--skip-kata", action="store_true", help="do not create .kata.toml")
    parser.add_argument("--remove-guard", action="store_true",
                        help="only remove the protected-branch push guard")


def librarian_rebind_options(parser):
    librarian_options(parser, f"Librarian MCP server name (default: preserve existing or "
                              f"{librarian.DEFAULT_LIBRARIAN_MCP_SERVER})", root_first=True)
    parser.add_argument("--audit", action="store_true",
                        help="opt in to the Librarian's private full-text audit log for managed bindings")
    parser.add_argument("--copilot-config", type=Path,
                        help="also bind this Copilot MCP config's Librarian server (never implicit)")


def run_setup(args):
    env_setup.setup(args.corpus, args.forge_binary, args.librarian_executable,
          args.librarian_reader, args.librarian_root, args.librarian_selection,
          librarian_mcp_name=args.librarian_mcp_name, without_dev_tools=args.without_dev_tools)


def run_configure_librarian(args):
    librarian.configure_librarian(args.librarian_root, args.librarian_executable,
                        args.librarian_reader, args.librarian_selection,
                        audit=args.audit, copilot_config=args.copilot_config,
                        librarian_mcp_name=args.librarian_mcp_name)


def run_register(args):
    env_core.settings()
    if services.forge_probe() is None:
        raise RuntimeError("start the Forge service or `forge-run` before registering a project")
    services.register_project(args.path)


# (name, help, argument setup, handler). Handlers look the target up when they run, so tests can
# patch it; a handler returns an integer exit status, and any other result means success.
COMMANDS = (
    ("setup", "create missing private settings without overwriting existing ones", setup_options,
     run_setup),
    ("run", "run supervised services; retain independent services and saved state", None,
     lambda args: services.serve()),
    ("stop", "signal only the verified local supervisor", None, lambda args: services.stop()),
    ("status", "show the verified supervisor and persistent project registry", None,
     lambda args: print(json.dumps(services.status(), indent=2))),
    ("accept", "read-only fresh-host acceptance of toolchains, Pi, MCP, services and credentials",
     accept_options, lambda args: int(bool(acceptance.accept(repos=args.repo)))),
    ("verify-pi-policy", "show and check the policy coder and roborev review Pi load (no model call)",
     policy_options, lambda args: int(bool(acceptance.verify_pi_policy(args.cwd)))),
    ("verify-handoff", "check a Forge Kata workspace's task, Pi, AgentsView and roborev linkage",
     handoff_options, lambda args: int(bool(handoff.verify_handoff(args.workspace, args.commit)))),
    ("set-key", "read the USAi key from a hidden terminal prompt or stdin; never supply it on the "
     "command line", key_options, lambda args: usai.set_key(private_only=args.private_only)),
    ("configure-agentsview-pricing", "price guarded USAi Sol deployments as their catalog models", None,
     lambda args: services.configure_agentsview_pricing()),
    ("configure-private-pi-tracking",
     "configure fresh AgentsView for private Pi usage only, without starting it", None,
     lambda args: services.configure_private_pi_tracking()),
    ("configure-tracking", "configure explicit Copilot/Pi archive sources", tracking_options,
     lambda args: services.configure_tracking(args.copilot_dir, args.pi_dir, args.archive_content)),
    ("install-agentsview-service", "enable the configured AgentsView user service", None,
     lambda args: services.install_agentsview_service()),
    ("agentsview-run", "run the standalone configured AgentsView service", None,
     lambda args: services.agentsview_run()),
    ("install-roborev-service", "enable the configured native roborev user service",
     roborev_install_options, lambda args: services.install_roborev_service(args.binary)),
    ("install-pi-extensions", "install pinned extensions in private Pi only", None,
     lambda args: env_setup.install_pi_extensions()),
    ("roborev-run", "run the standalone configured roborev service", roborev_run_options,
     lambda args: services.roborev_run(args.node_executable)),
    ("install-forge-service", "enable the configured Forge user service", None,
     lambda args: services.install_forge_service()),
    ("forge-run", "run the configured Forge service in the foreground", forge_run_options,
     lambda args: services.forge_run(args.node_executable)),
    ("install-kata-service", "enable the configured Kata user service", None,
     lambda args: services.install_kata_service()),
    ("list-models", "refresh advertised USAi model IDs using the private key", catalog_options,
     lambda args: usai.list_models(args.base_url)),
    ("configure-provider", "set non-secret USAi connection details", provider_options,
     lambda args: env_setup.configure_provider(args.base_url, args.model, args.api, review_model=args.review_model)),
    ("register", "register an existing local Git project without editing it", path_options,
     run_register),
    ("init-repo", "initialize Forge, roborev, Kata and the protected-branch push guard in another Git repo",
     init_repo_options, lambda args: repo_setup.init_repo(args.path, project=args.project, skip_kata=args.skip_kata,
                                                 remove_guard=args.remove_guard)),
    ("configure-librarian", "rebind the private Librarian MCP server to an isolated Librarian instance",
     librarian_rebind_options, run_configure_librarian),
)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    handlers = {}
    for name, help_text, options, handler in COMMANDS:
        subparser = commands.add_parser(name, help=help_text)
        if options:
            options(subparser)
        handlers[name] = handler
    args = parser.parse_args()
    try:
        status = handlers[args.command](args)
        return status if isinstance(status, int) else 0
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

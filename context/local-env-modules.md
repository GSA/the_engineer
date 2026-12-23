# local_env modules

`scripts/local_env.py` is the CLI table and a read-only facade. The code lives in
focused modules under `scripts/`; `import local_env`, `from local_env import x` and
`local_env.x` still resolve every name they define.

| Module | Owns |
| --- | --- |
| `env_core.py` | `ROOT`, `RUNTIME_ROOT`, `STATE`, toolchain pins, the Pi version and extensions, ports (`configure_ports`), `SERVICES`/`UNITS`, loopback and private-file helpers, `settings()`, `base_environment()` |
| `usai.py` | `USAI_BASE_URL`, default models, model families and limits, key storage (`usai_key_path`, `save_key`, `set_key`), the model catalog, Pi subagent settings |
| `librarian_binding.py` | Optional Librarian MCP binding: resolve, validate, rebind (`configure_librarian`), unmanaged-binding report |
| `env_setup.py` | `setup`, daemon and MCP configs, Forge launcher profiles and migration, `configure_provider`, Pi extension installation |
| `pi_launchers.py` | `pi_launch`, `github_cli_launch`, `terminal_launch`, `exec_launcher`, workspace scratch environment |
| `services.py` | Forge, Kata, roborev and AgentsView clients and units, tracking, `status`, `serve`, `stop` |
| `accept.py` | Read-only host acceptance: `accept` (one `check_*` function per check, listed by `host_checks`), `accept_repo`, `verify_pi_policy` |
| `handoff.py` | `verify_handoff` (`HandoffChecks`: one method per task, worktree, Pi, AgentsView and roborev linkage probe), `handoff_get`, `roborev_jobs` |
| `repo_setup.py` | `init_repo` and `init_repo_services`: the real Forge, roborev and Kata bindings for the `repo_init` step runner |

Module dependencies run one way: `env_core` imports no sibling, and each other module
imports only the ones above it in the table (`pi_launchers` also imports `env_setup`;
`accept` imports `env_core`, `usai`, `librarian_binding`, `pi_launchers`, `services` and
`repo_init`; `handoff` imports only `env_core`; `repo_setup` imports `accept`, `handoff`,
`services` and `repo_init`). `repo_init.py` (the protected-branch push guard and the
`init-repo` step runner) is standard library only and is not part of the facade; reach it as
`import repo_init`, or through `local_env.repo_init_module()`.

## Patching in tests

Read through the facade; patch on the module that defines the name. Assigning or
patching a moved name on `local_env` raises `AttributeError` naming that module, so
a patch cannot silently miss the code under test.

```python
import services
with patch.object(services, "forge_probe", return_value=None): ...
```

`local_env._OWNERS[name]` maps each name to its module. Tests live beside the
code: `test_env_core.py`, `test_usai.py`, `test_librarian_binding.py`,
`test_env_setup.py`, `test_pi_launchers.py`, `test_services.py`, `test_accept.py`,
`test_handoff.py`, `test_repo_setup.py`, `test_repo_init.py`,
and `test_local_env.py` for the facade and CLI table. `test_support.LocalEnvironmentCase`
is the configured private environment they share.

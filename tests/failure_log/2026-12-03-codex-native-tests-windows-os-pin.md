- date: 2026-12-03
- test: `tests/test_published_agent_config.py::TestOrdinaryCodexNativeConfig`
- kind: test bug
- PR: #2003

`TestOrdinaryCodexNativeConfig.native_writes` did not pin `managed_files.current_os` or
`codex.current_os` to `OS.LINUX`. On Windows CI runners, `reconcile_codex_native_config()`
returned `False` for all POSIX-native tests in the class. Pinned both to `OS.LINUX` in the
fixture (Windows tests in the class already override them to `OS.WINDOWS`).

- date: 2026-12-17
- test: `tests/test_agent_codex.py::TestCodexAppCatalog::test_global_configure_preserves_user_desktop_catalog`
- kind: test bug
- PR: not yet opened

The global-scope test used the suite's default absent machine-wide Codex path, so configure
correctly rejected the platform before reaching the Desktop scope check. The test now isolates
the machine-wide write boundary while asserting the real per-user files remain unchanged.

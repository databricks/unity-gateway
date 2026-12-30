- date: 2026-12-22
- test: `tests/test_configure_preserve_sessions.py::TestPublishedGlobalPreserveSessions::test_global_codex_hooks_require_administrator[native-hooks]`
- kind: test bug
- PR: #2611

The native hook case used the wrong managed-config field shape, so normalization ignored the hooks and the CLI correctly continued. Put the fixture under `agent_native_config.codex.requirements` to exercise the administrator check.

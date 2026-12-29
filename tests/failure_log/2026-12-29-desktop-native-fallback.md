- date: 2026-12-29
- test: `tests/test_codex_adapter_diagnostics.py::test_main_enters_controls_after_global_options`
- kind: change detector
- PR: #2683

The adapter now falls back to the native Codex executable when session-control configuration fails, so the prior test expectation that it exits before launching the app server was no longer valid. The test now checks that the original argv reaches the native executable and diagnostics remain sanitized.

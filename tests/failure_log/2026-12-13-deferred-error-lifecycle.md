- date: 2026-12-13
- test: `tests/test_codex_savings.py::test_deferred_child_usage_preserves_controls`
- kind: test bug
- PR: #2247

The new deferred-error case omitted the child's turn events, so its later spawn
receipt correctly kept totals unavailable for unobserved work. Preserve the original
completed child turn before adding an error that arrives ahead of its spawn receipt.
The assertions then isolate whether replay retains the error's routing control.

- date: 2026-12-29
- test: `tests/test_compact_codex_hook.py::test_routed_codex_hook_keeps_compact_context`
- kind: caught regression
- PR: #2787

Escaped Windows paths made the hook discard the research safety rule to fit its budget.
The hook now preserves the routing facts and pointer, and the test checks escaped wire size.
The related tests use named fact groups, the public revision list and the real give-up path.

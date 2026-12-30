- date: 2026-12-29
- test: `tests/test_compact_codex_hook.py::test_routed_codex_hook_keeps_compact_context`
- kind: change detector
- PR: #2787

The long-path test expected an executable path resolver. The hook now retains the absolute
pointer and shortens its workflow instead; the test also checks the final byte budget.

- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_modified_interpreter_hook_is_never_replaced_or_trusted`
- kind: caught regression
- PR: #2617

A hook with inconsistent interpreter paths could be treated as owned. Require both platform commands to match the same reconstructed group.

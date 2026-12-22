- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_legacy_hook_is_replaced_without_touching_other_hooks`
- kind: caught regression
- PR: #2617

Setup left the previous Desktop hook in place alongside the current hook. Remove and revoke only the unmodified legacy UG hook during setup.

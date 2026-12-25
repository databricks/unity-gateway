- date: 2026-12-25
- test: `tests/test_codex_desktop_routing.py::test_legacy_hook_is_replaced_without_touching_other_hooks`
- kind: change detector
- PR: pending

Legacy hook migration also installs and approves the usage hook; existing user hooks remain checked.

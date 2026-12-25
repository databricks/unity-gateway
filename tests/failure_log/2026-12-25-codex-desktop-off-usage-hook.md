- date: 2026-12-25
- test: `tests/test_codex_desktop_routing.py::test_manual_off_clears_opt_in_hook_and_trust`
- kind: change detector
- PR: pending

Desktop opt-out now removes both UG hook trust records; the test checks the additional removal.

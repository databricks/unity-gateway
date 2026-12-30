- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_personal_routes_only_unspecified_child_model`
- kind: change detector
- PR: #2617

Desktop now routes direct gateway IDs in sessions without an explicit catalog. Assert that ID in each native spawn form.

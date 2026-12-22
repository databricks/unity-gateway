- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_global_without_static_list_uses_cli_discovery`
- kind: change detector
- PR: #2617

Desktop now routes direct gateway IDs in sessions without an explicit catalog. Assert that the discovered Terra ID reaches the spawn unchanged.

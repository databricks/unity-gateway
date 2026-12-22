- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_preserves_native_delegation[wrong_workspace]`
- kind: test bug
- PR: #2617

The workspace-switch case referenced a selector constant from another test module. Replaced it with the selected workspace ID used by the fixture.

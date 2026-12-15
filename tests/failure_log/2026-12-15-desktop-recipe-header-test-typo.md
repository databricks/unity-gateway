- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_desktop_refuses_legacy_recipe_header`
- kind: test bug
- PR: #2416

Both parameter cases failed before exercising the product because the test misspelled `tomlkit`. The corresponding header restriction was subsequently removed.

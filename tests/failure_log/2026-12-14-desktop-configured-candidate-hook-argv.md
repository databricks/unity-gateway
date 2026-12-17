- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_ug_selected_catalog_v2_routes_at_http_boundary`
- kind: test bug
- PR: #2231

The new multi-candidate scenario used a helper hardcoded to a single child candidate.
Runtime correctly rejected argv that differed from the installed hook's binding. Exercise
the installed hook argv instead; retain the exact binding guard and assert actual router
request candidates, serialization, response and decision.

Current coverage: `test_configure_on_http_selection_off_journey` executes installed argv and checks candidates, response and decision correlation.

- date: 2026-12-17
- test: `tests/test_smart_router_demo_session_integrity.py::test_setting_trace_ignores_pytest_cache_but_rejects_project_edits`
- kind: test bug
- PR: #2516

The setting verifier rejected a correct live answer because running pytest created
a cache in the workdir. Exclude that generated directory from comparisons on
both sides while continuing to reject source edits.

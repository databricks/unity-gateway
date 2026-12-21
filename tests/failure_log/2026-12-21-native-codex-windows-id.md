- date: 2026-12-21
- test: `tests/test_native_codex_smart_router.py::test_unverified_spawns_keep_native_selection`
- kind: test bug
- PR: #2616

Pytest used the 150,000-byte stream fixture as part of the test ID. Windows
refused the corresponding PYTEST_CURRENT_TEST environment variable before the
test ran. Short descriptive case IDs keep the full oversized input and the
same assertion on native model selection.

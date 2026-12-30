- date: 2026-12-30
- test: `tests/test_codex_smart_router_logs.py::test_logs_capability_does_not_replace_existing_usage`
- kind: test bug
- PR: #2683

The plain usage-report assertion inherited an optional usage-link URL from the
calling session. The real router correctly appended that link, but this fixture
expected the undecorated report. Remove that optional input on the fixture's
monkeypatch stack before constructing the router. Exact report and invalid-action
assertions remain unchanged; the savings suite retains explicit link coverage.

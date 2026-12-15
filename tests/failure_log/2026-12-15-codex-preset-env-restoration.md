- date: 2026-12-15
- test: `tests/test_codex_smart_routing_v2.py::test_codex_session_routing_under_default_and_auto_versions[None-fresh]`
- kind: test bug
- PR: #2231

The test applied a preset directly without restoring its new environment flags, leaking them into later tests. Preserve all preset keys on the fixture's monkeypatch stack.

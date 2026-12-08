- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_ambiguous_workspace_selector_refuses_configure`
- kind: caught regression
- PR: #2231

Case variants of the same native workspace selector were collapsed during comparison, hiding an
ambiguous header configuration. Routing setup now rejects duplicate selector names
case-insensitively.

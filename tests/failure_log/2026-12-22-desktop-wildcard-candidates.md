- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_wildcard_candidates_never_include_other_sources`
- kind: caught regression
- PR: #2617

Literal comparison dropped allowed wildcard models. Expand against visible catalog IDs while excluding other schemas, nested provider IDs and hidden entries.

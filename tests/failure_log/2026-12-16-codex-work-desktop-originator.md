- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_managed_hook_routes_only_desktop_spawns`
- kind: caught regression
- PR: #2231

The managed hook skipped native spawns from `codex_work_desktop` before contacting the router. The hook now recognizes both Desktop originators and still ignores Codex CLI.

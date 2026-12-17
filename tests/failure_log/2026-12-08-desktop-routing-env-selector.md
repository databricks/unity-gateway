- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_dynamic_workspace_selector_refuses_configure_without_writes`
- kind: caught regression
- PR: #2231

Native Codex `env_http_headers` can override a static workspace selector at runtime. Desktop
routing now refuses dynamic workspace selectors before writing hooks or routing state, regardless
of the environment variable's current value.

Historical: the named configure/no-write test no longer exists; runtime dynamic-selector rejection is a narrower check.

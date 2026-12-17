- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_runtime_rejects_dynamic_workspace_selector_without_auth`
- kind: caught regression
- PR: #2231

The runtime routing check trusted a matching static selector while ignoring a native environment
selector that could change the selected workspace. It now fails open before authentication when
native configuration includes a dynamic workspace selector.

Current coverage: the stale-context `dynamic` parameter tests runtime refusal before authentication; the former named node is absent.

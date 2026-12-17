- date: 2026-12-15
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: change detector
- PR: #2231

Routing commands are inherently user-only; the removed no-op --user option remained in the native macOS journey. Remove it from both on and off without changing native admission, routed child/model correlation, explicit-model bypass or off assertions. Native execution requires CI; local collection is not a live pass.

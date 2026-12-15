- date: 2026-12-15
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: change detector
- PR: #2231

The macOS journey waited for a selected-model task prefix after successful routes
stopped modifying task text. It now compares the completed child's native transcript
model with the routing decision and retains file-read and parent-model checks.
Native child-header rendering is deferred; no live macOS pass is claimed.

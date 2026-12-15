- date: 2026-12-14
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: test bug
- PR: #2231

The hook-approval helper searched for `--desktop-routing-v1` in the rendered terminal text, but
Codex wraps the command across lines between `--desktop-` and `routing-v1`. The native UI did show
the correct handler. The helper now compares terminal wrapping-insensitive text before pressing
the per-handler trust key.

Historical: approval now uses the native hook API, not terminal trust keys.

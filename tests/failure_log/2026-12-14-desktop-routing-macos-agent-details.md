- date: 2026-12-14
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: test bug
- PR: #2231

The routed child completed, but Desktop kept its created-agent details collapsed. The journey
waited for the selected-model preview without expanding the `Created an agent` card. It now clicks
that visible card before reading the routed assignment preview.

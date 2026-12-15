- date: 2026-12-13
- test: `tests/test_codex_desktop_routing.py::test_real_native_payload_routes_using_transcript_and_preserves_input`
- kind: change detector
- PR: #2231

Main now preserves an explicitly named child model rather than routing it. The
Desktop success case still supplied that model and expected a rewrite. It now
requests automatic selection; a separate case requires named child models to
bypass classification. Rebase resolution also preserves the CLI's orchestration
behavior while keeping Desktop routing independent of CLI model pins.

Current native-protocol success and fallback cases retain explicit-model bypass; the former success node is absent.

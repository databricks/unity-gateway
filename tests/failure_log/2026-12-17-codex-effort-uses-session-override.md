- date: 2026-12-17
- test: `tests/test_routed_effort_wiring.py::test_codex_effort_uses_session_override`
- kind: change detector
- PR: #2510

The test pinned a session-control override of `ENABLE_SMART_ROUTING_EFFORT`
reaching the Codex select in both directions. The revision record now owns
acceptance, so the control only adjusts a flag that applies to the legacy
no-selector path, where routing must already be on. Deleted with its file
rather than rewritten: the flag-only wiring it asserted is gone, and the
acceptance matrix in `tests/test_smart_routing_effort.py` covers the
legacy-path gate.

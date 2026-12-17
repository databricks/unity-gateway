- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_routed_desktop_notice_is_compact_and_reason_stays_logged`
- kind: caught regression
- PR: #2231

The Desktop hook passed `show_notice=True` to the shared Codex routing helper. That helper formats
subagent notices as a fixed-width box containing the prompt and routing reason, which Desktop
rendered as a large wrapped banner. Desktop now suppresses that shared notice and returns one
plain selected-model line in its native notice fields and child assignment. The detailed rationale
remains in the routing decision record. Shared CLI routing still uses and tests the boxed notice.

Superseded: Desktop now emits neither a success notice nor an assignment prefix.

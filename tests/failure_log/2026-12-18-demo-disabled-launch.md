- date: 2026-12-18
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_live_demo_stops_if_claude_cannot_route[False]`
- kind: caught regression
- PR: #2555

The live demo could reach an ordinary Claude launch when routing was
disabled after preflight. Reject that launch before starting Claude so
the demo never runs without routing or loses a user's edits on exit.

- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_revision_timeout_is_synchronously_audited`
- kind: change detector
- PR: #2782

The test compared a timed-out spawn's denial with an exact `{"deny": reason}` dict. The gated
denial now carries `fail_closed: true` as its protocol marker, so the assertion pins the marker
alongside the reason. The denial and its synchronous audit row are unchanged.

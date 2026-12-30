- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_revision_slow_post_pick_is_denied_and_audited`
- kind: change detector
- PR: #2782

The test compared a late-pin denial with an exact `{"deny": reason}` dict. The gated denial now
carries `fail_closed: true` as its protocol marker, so the assertion pins the marker alongside the
reason. The denial and its audit row are unchanged.

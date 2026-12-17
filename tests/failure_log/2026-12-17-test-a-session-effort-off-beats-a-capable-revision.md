- date: 2026-12-17
- test: `tests/test_smart_routing_effort.py::test_a_session_effort_off_beats_a_capable_revision`
- kind: change detector
- PR: TBD-registry

The test pinned a session-control off of `ENABLE_SMART_ROUTING_EFFORT`
overriding a capable revision's routed effort. The flag is no longer a session
control or an acceptance input, so the older ug's controls drop the key on the
read and the recorded revision decides — renamed to
`test_a_stale_effort_export_does_not_beat_a_capable_revision`, asserting the
routed level survives the stale export for both agents.

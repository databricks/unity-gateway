- date: 2026-12-17
- test: `tests/test_smart_routing_effort.py::test_a_session_effort_off_beats_a_capable_revision`
- kind: change detector
- PR: #2517

The test pinned a session-control off of `ENABLE_SMART_ROUTING_EFFORT`
overriding a capable revision's routed effort. The retirement makes that
override dead: no live path writes the key — the native mod's setters and
toggles, the session-controls allowlist (`_ALLOWED_KEYS`) and the Cowork
configure step all dropped it, and no preset sets it, leaving the
retirement's own read as the only reference — so an older ug's controls drop
the key on the read and the recorded revision decides. Renamed to
`test_a_stale_effort_export_does_not_beat_a_capable_revision`, asserting the
routed level survives the stale export for both agents.

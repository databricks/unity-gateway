- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_revision_incident_503_denied`
- kind: change detector
- PR: #2782

Those tests compared the gated mod denial with an exact `{"deny": reason}` dict. The gate now
adds `fail_closed: true` so the native mod can tell its denial from the reviewer's price
refusal, so the failure came from the marker, not from a lost deny. The assertions now pin
the marker alongside the reason. The same change touched `test_revision_slow_post_pick_is_denied_and_audited`
and `test_revision_timeout_is_synchronously_audited`.

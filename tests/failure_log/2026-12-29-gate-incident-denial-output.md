- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_revision_incident_503_denied`
- kind: change detector
- PR: #2782

The test compared the gated 503 denial with an exact `{"deny": reason}` dict. The gate now adds
`fail_closed: true` so the native mod can tell its denial from the reviewer's price refusal. The
assertion now pins the marker alongside the reason; the denial itself is unchanged.

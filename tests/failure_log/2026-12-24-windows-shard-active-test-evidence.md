- date: 2026-12-24
- test: `tests/test_unit_lifecycle.py::test_shard_preserves_private_lifecycle_evidence`
- kind: pending investigation
- PR: #2683

Windows unit shard 23 exceeded the existing ten-minute job limit. Its coverage
guard failed correctly. No active test or usable thread stack was captured, so
the exact test and cause remain unknown.

The existing lifecycle recorder now writes bounded planned source names with
parameter suffixes removed, numeric local IDs and fixed pending phases. Out-of-tree,
unplanned or invalid names are withheld. Limit exhaustion explicitly makes active
tracking unavailable; existing timing counters remain intact. It adds no polling
thread, raw parameters, locals, reports, environment or command lines.

Actual pytest and xdist checks retain exit outcomes and validate phase capture,
privacy and limits. Their temporary test root is explicit, matching CI's repository
layout. Shard selection, sixty-second faulthandler, job limit and coverage checks
remain unchanged. This adds evidence, not a speculative Windows fix.

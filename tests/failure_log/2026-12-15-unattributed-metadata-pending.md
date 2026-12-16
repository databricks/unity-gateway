- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_unattributed_metadata_does_not_hide_completed_savings`
- kind: caught regression
- PR: #2247

An unknown thread's settings or spawn activity hid valid session savings even when
no usage arrived from that thread. The pending count treated every deferred event
as work. Both metadata cases reproduced the failure with each native receipt format
on `bbd0be3`.

Only deferred usage and error events now count as pending work. Metadata stays
buffered for later attribution, with the existing overflow checks. The regression
checks exact footer and usage-report costs, then verifies that actual usage from
the unknown thread still suppresses incomplete totals.

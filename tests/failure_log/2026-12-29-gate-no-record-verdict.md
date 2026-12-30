- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_guard_without_the_revision_record`
- kind: change detector
- PR: #2782

The test expected a verdict of ON, sent by the mod with no readable revision record, to deny a
router 503. The acceptance spec says an unknown controls state never denies, and a missing record
leaves the revision unknown. The verdict is now ignored without a record, so the spawn takes main's
fallback and the test asserts no denial. The same missing-record case is covered for the real hook
by `test_forged_verdict_without_a_revision_record_matches_main`.

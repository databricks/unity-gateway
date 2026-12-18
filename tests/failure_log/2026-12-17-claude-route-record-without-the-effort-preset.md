- date: 2026-12-17
- test: `tests/test_routed_effort_core.py::test_claude_route_record_without_the_effort_preset_changes_nothing`
- kind: change detector
- PR: #2510

The test asserted that an effort flag of `0` leaves a Claude route record
unchanged. Acceptance now follows the session revision, so a capable revision
carries the level regardless of the flag; the sibling `_claude_route_record`
tests were rewritten to select a capable revision through the autouse fixture
instead of exporting the flag. Deleted: the flag-off outcome is covered by the
`_v0`-revision and no-record rows of
`tests/test_smart_routing_effort.py::test_routed_effort_acceptance_follows_the_revision_record`.

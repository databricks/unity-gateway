- date: 2026-12-15
- test: `tests/test_desktop_setup.py::test_configure_rebuilds_reserved_uuid_without_state_and_keeps_known_preferences`
- kind: change detector
- PR: #2424

The test now expects a known local preference to survive even without saved UG state, while an
unknown `userOwned` field is removed from the reserved profile.

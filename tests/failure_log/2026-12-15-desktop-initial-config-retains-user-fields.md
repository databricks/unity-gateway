- date: 2026-12-15
- test: `tests/test_desktop_setup.py::test_configure_rebuilds_reserved_uuid_without_state_and_keeps_known_preferences`
- kind: change detector
- PR: #2424

The test now expects a device-level folder preference to survive even without saved UG state,
while an unknown `userOwned` field is removed. Workspace-bound network preferences require a
matching workspace identity and are not retained from an unowned or stale profile.

- date: 2026-12-15
- test: `tests/test_desktop_setup.py::test_reconfigure_refreshes_owned_fields_and_keeps_known_preferences`
- kind: change detector
- PR: #2424

The test now expects the profile's known local preferences to survive reconfigure while
unallowlisted fields are removed.

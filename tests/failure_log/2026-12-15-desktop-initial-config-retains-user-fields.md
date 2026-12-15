- date: 2026-12-15
- test: `tests/test_desktop_setup.py::test_configure_overwrites_reserved_uuid_without_ownership_record`
- kind: change detector

The test expected the reserved profile's `userOwned` field to be deleted when UG took ownership
of its UUID. Configure now refreshes UG-owned fields and retains other profile fields.

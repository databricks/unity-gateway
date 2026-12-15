- date: 2026-12-15
- test: `tests/test_desktop_setup.py::test_reconfigure_refreshes_existing_profile_without_deletion`
- kind: change detector

The test expected a non-UG `userOwned` field to be removed during reconfigure. Configure now
refreshes UG-owned fields and retains other profile fields.

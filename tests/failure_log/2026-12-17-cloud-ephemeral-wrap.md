- date: 2026-12-17
- test: `tests/test_cloud.py::test_ephemeral_cannot_change_existing_storage`
- kind: test bug
- PR: #2489

At 80 columns, Rich wrapped the error between “original” and “storage” on Linux and Windows.
The test now ignores panel borders, checks the rejected flag and message, and verifies that
UG does not create, delete or launch anything.

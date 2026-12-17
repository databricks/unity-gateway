- date: 2026-12-17
- test: `tests/test_cloud_activity.py::test_busy_refreshes_idle_expires_and_owner_exit_ends_the_reporter`
- kind: test bug
- PR: #0

The new fake-clock test expected an escaped string instead of the single byte
sent over the socket. Corrected the expected payload. Production code was unchanged.

This change is local. Replace #0 when opening the PR.

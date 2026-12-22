- date: 2026-12-21
- test: `tests/test_configure_preserve_sessions.py::TestPublishedGlobalPreserveSessions`
- kind: test bug
- PR: #2495

The isolated global-configure fixture used a user-owned Python installation. Supply a protected
runtime selection in the fixture so these tests continue to exercise session preservation.

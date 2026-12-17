- date: 2026-12-17
- test: `tests/test_smart_routing_effort.py::test_a_session_effort_off_beats_a_capable_revision`
- kind: change detector
- PR: #2517

The test's off source was the session-controls file, and the flag is no
longer a session-control key — an older ug's file drops it on the read — so
the off moved to the live path that remains, the user's own shell export.
The explicit-off check itself is kept, reading the effective environment, and
the test asserts the off still beats a capable revision for both agents.

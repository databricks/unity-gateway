- date: 2026-12-28
- test: `tests/test_session_controls_per_session.py::test_a_session_id_that_is_not_a_plain_token_never_names_a_file`
- kind: change detector
- PR: #2672

Review found that an agent-view session whose ID is missing or invalid fell back to writing the
launch's shared controls, so turning routing off there changed the default every sibling session
follows. The write is now refused for such a launch, so the test asserts the refusal and that the
launch's controls are untouched, where it used to assert the fallback write. Launches without a
per-session directory keep their shared writes (covered by a new test).

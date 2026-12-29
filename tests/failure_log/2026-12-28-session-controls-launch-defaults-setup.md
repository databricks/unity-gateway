- date: 2026-12-28
- test: `tests/test_session_controls_per_session.py::test_a_session_without_its_own_controls_follows_the_launch_defaults`
- kind: test bug
- PR: #2672

The test set the launch's starting controls with the session-level writer and no session ID, which
an agent-view launch now refuses. ug writes those starting controls itself (as `route_validation`
does with `atomic_write_json`), so the test now does the same.

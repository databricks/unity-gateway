- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: test bug
- PR: #2423

On one Windows run the first chat never started: after the pick the journey focused the composer
and sent the prompt's keys, but the composer stayed empty and the app listed no session, so the
reply wait timed out. On Windows the journey now checks that the composer holds the prompt before it
presses Return, and types it once more only when the composer is still empty.

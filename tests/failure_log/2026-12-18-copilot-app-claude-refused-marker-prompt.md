- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: test bug
- PR: #2423

On one macOS run, Claude Haiku 4.5 refused the bare "Reply with exactly <marker> and nothing else."
prompt under the app's system prompt, saying it doesn't align with software engineering tasks, so
the reply never held the marker. The journey's prompt now frames the marker as a build id for
checking the coding session's model connection.

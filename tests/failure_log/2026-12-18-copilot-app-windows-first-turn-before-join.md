- date: 2026-12-18
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: caught regression
- PR: #2423

On Windows the first chat on a Databricks row failed: the gateway answered 401 ("Credential was not
sent"), and on other runs closed the connection without a response. The turn's requests carried
the row's placeholder `x-api-key` instead of the session's Databricks bearer, and none of the
session's headers. The plugin's extension for that chat checked whether it runs under the app by
listing the processes through PowerShell, which timed out after 10 s on the runner, so it joined
the session only after the first turn had gone out. The app's runtime marks every extension it
starts, and that marker already decided the check, so the extension now skips the process listing
when the marker is set. macOS took the same path, but `ps` returns in milliseconds there.

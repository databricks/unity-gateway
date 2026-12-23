- date: 2026-12-23
- test: `tests/test_databricks.py::TestGetDatabricksToken::test_failed_help_does_not_advertise_no_browser`
- kind: change detector
- PR: pending

The expired-or-invalid-credentials error no longer says no access token. Updated the assertion while retaining the failed-help and login checks.

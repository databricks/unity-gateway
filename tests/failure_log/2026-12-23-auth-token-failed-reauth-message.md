- date: 2026-12-23
- test: `tests/test_databricks.py::TestGetDatabricksToken::test_failed_supported_reauth_does_not_refetch`
- kind: change detector
- PR: pending

The expired-or-invalid-credentials error no longer says no access token. Updated the assertion while retaining the failed-reauthentication and refetch checks.

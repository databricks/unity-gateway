- date: 2026-12-23
- test: `tests/test_databricks.py::TestGetDatabricksToken::test_skipped_reauth_failure_is_not_memoized`
- kind: change detector
- PR: pending

The missing-credentials error now identifies a missing login instead of saying no access token. Updated the assertion while retaining the reauthentication and memoization checks.

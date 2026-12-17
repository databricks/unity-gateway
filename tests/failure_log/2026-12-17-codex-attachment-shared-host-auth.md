- date: 2026-12-17
- test: `tests/test_databricks.py::TestGetDatabricksToken::test_attachment_price_refresh_reuses_foreground_token_on_shared_host`
- kind: caught regression
- PR: #2477

Attachment pricing passed a workspace-selector key to token lookup, missing the
foreground launch's bare-host credential cache and fetching the token again.
Use the bare host for authentication while retaining the workspace selector for
price requests and storage. The regression check requires successful pricing
without another credential fetch or login.

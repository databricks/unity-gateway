- date: 2026-12-03
- test: `tests/test_managed_model_lifecycle.py::test_claude_model_lifecycle` (and 5 more in it and `tests/test_managed_resolve.py::TestStateFileIsNotRewritten`)
- kind: change detector
- PR: #2040

Best-effort managed-config reads now fetch their token through
`fetch_databricks_token_without_reauth` instead of `get_databricks_token`, so these
fixtures' `get_databricks_token` stub no longer covered the read: the real best-effort
fetch ran the `databricks` CLI, which passed on a machine with the CLI installed but
failed with `FileNotFoundError` on CI runners without it. The fixtures now fail the
shared `_fetch_databricks_token` like an unauthenticated CLI, their original intent.

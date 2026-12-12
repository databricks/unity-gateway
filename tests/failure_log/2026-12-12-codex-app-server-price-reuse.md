- date: 2026-12-12
- test: `tests/test_codex_savings.py::test_orchestrated_app_server_reuses_prices_across_launches`
- kind: caught regression
- PR: #2333

App-server launches stored their workspace price cache inside a new session directory, so each launch fetched every model again. The cache now persists across launches and refreshes only missing models.

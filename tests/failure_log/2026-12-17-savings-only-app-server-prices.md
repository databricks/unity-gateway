- date: 2026-12-17
- test: `tests/test_codex_savings.py::test_savings_only_app_server_does_not_block_on_unused_prices`
- kind: change detector
- PR: #2477

The test assumed external app-servers could never use savings prices and pinned
the absence of configuration and refresh calls. Attachments now consume both.
Replace those assertions with savings-only cases in the existing trickling-HTTP
test. The server publishes configuration before any price request; the attached
terminal starts the refresh without waiting for slow metadata or rates.

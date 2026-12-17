- date: 2026-12-17
- test: `tests/test_codex_savings.py::test_app_server_does_not_wait_for_trickling_prices`
- kind: caught regression
- PR: #2477

The external-server savings setup waited for prices even without orchestration.
The stronger readiness check failed for both hosted rates and custom metadata.
Savings-only servers now publish their model list without fetching rates; an
attaching terminal refreshes missing prices in the background. The test checks
that the server becomes ready before any price request and that the attachment
returns while the response is still trickling. Orchestration retains its bounded
prewarm.

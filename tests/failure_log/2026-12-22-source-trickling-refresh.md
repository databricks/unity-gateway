- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_orchestrated_app_server_does_not_wait_for_trickling_prices`
- kind: change detector
- PR: #2637

The custom-source case waited for a metadata GET. The test now trickles the rates POST for both source types and retains the bounded-launch assertion.

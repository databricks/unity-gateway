- date: 2026-12-22
- test: `tests/test_cuj_evidence.py::test_custom_main_accounting_preserves_errors_without_waiting_for_pending_requests`
- kind: test bug
- PR: #2637

The recorded request was changed to the query endpoint but its expected body still used the previous field name. The assertion now matches the request's `model_sources` field.

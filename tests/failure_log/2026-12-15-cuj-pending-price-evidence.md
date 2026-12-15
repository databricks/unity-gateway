- date: 2026-12-15
- test: `tests/test_cuj_evidence.py::test_custom_main_accounting_preserves_errors_without_waiting_for_pending_requests`
- kind: test bug
- PR: #2247

The mid-session accounting capture waited for unfinished pricing requests. A response
timeout could replace the original test failure and prevent saving completed exchanges
and usage. The capture now reads only available responses; its existing non-JSON error
cases also include an unfinished request and retain the completed error and usage evidence.

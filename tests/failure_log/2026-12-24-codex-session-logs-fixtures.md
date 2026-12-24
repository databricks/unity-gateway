- date: 2026-12-24
- test: `tests/test_codex_smart_router_logs.py::test_native_report_matches_cli_and_preserves_history`, `tests/test_smart_router_logs_cli.py::test_codex_logs_fallback_reads_bound_history_while_off`
- kind: test bug
- PR: not created

New parity fixtures froze the reader clock in the future while filesystem mtimes
remained real. Creating the other session correctly expired the first session's
file. Use a past clock for deterministic rendering without triggering retention.
The CLI case also expected an entire long preview where the existing table
intentionally truncates to fit the recorded model; use a short task marker.
Production retention and table behavior remain unchanged.

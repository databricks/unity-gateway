- date: 2026-12-08
- test: `tests/test_codex_savings.py::test_usage_report_failure_preserves_footer_and_later_reports`
- kind: caught regression
- PR: #2206

A usage-report exception cleared an otherwise valid footer through the accounting
failure handler. The regression failed with `None` instead of the retained estimate.
Report failures now log and return unavailable without changing the footer; failed
accounting saves still hide stale estimates. The same case verifies a later report
succeeds without restarting the collector.

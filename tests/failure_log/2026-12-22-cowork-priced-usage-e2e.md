- date: 2026-12-22
- test: `tests/test_macos_cowork_harness.py::test_usage_report_requires_priced_tables`
- kind: caught regression
- PR: #2476

The Desktop check accepted an unavailable estimate because it only matched the usage heading. It now requires priced totals and populated request and model tables.

- date: 2026-12-01
- test: `tests/test_databricks.py::test_gateway_catalog_invalid_utf8_returns_failure`
- kind: caught regression
- PR: #1951

A successful gateway response with invalid UTF-8 raised before JSON parsing; the shared JSON helper now reports a failed response so cache refresh preserves the old cache and launch continues.

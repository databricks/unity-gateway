- date: 2026-11-30
- test: `tests/test_databricks.py::TestFetchAnthropicGatewayModels::test_stops_before_accepting_an_unbounded_catalog`
- kind: caught regression
- PR: #1951

Fresh pagination cursors could continue indefinitely; incomplete discovery now fails after 100 pages without accepting a partial catalog.

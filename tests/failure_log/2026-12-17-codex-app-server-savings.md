- date: 2026-12-17
- test: `tests/test_codex_remote_savings.py::test_external_app_server_prepares_optional_collector[True]`
- kind: caught regression
- PR: pending

An opted-in externally owned Codex app-server omitted the savings configuration,
so an attached terminal could not start the collector. Prepare that configuration
for external app-servers as well as interactive launches. The disabled case still
does not start a collector.

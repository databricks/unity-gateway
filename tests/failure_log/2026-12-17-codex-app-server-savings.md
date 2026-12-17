- date: 2026-12-17
- test: `tests/test_codex_savings.py::test_launch_refreshes_prices_for_savings_or_orchestration`
- kind: caught regression
- PR: #2477

An opted-in externally owned Codex app-server omitted the savings configuration,
so an attached terminal could not start the collector. Prepare that configuration
for external app-servers as well as interactive launches. The disabled case still
does not start a collector.

The collector start/stop checks now share the existing launch-pricing scenario,
which covers interactive and external app-server launches.

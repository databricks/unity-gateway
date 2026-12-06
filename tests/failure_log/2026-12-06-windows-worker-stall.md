- date: 2026-12-06
- test: `tests/test_mcp_web_search_concurrency.py::test_queued_cancellation_never_enters_http`
- kind: pending investigation
- PR: #2169

[Windows unit shard 63](https://github.com/databricks/unity-gateway/actions/runs/47642127483/job/146058810867)
reported seven failures and three teardown errors: web-search worker gates never
started, the server did not drain after EOF, an MCP child did not respond, and a
collection subprocess exceeded 30 seconds. Several waits failed again on the
existing test retry. The runner spent roughly 100 seconds starting four pytest
workers. These observations do not establish resource starvation, TLS setup delay,
a process problem, or a dispatcher deadlock.

The parent Gemini diagnostics did not execute on this shard. Adding its test file
changed one shard unit from traffic-ledger tests to the existing Pi diagnostics;
an ordering interaction is not excluded. No matching open fix was found. PR 2140
covers different web-search provider subprocess cases, not these worker gates.

This separate diagnostics-only change records Python thread locations when a unit
test fails, before fixture cleanup. It retains at most 32 threads and 32 frames
per thread, with basename/function/line, PID, time, Python/platform and test phase.
It reads no locals, source lines, thread names, environment values or full paths.
The existing `unit-shard-<OS>-<shard>` JUnit artifact carries the
`worker_thread_snapshot` property, including first-attempt failures that later pass.
Snapshots are available only in the artifact. They distinguish threads waiting
in Python locks or TLS setup from a response thread waiting on a subprocess pipe;
they cannot
inspect native stacks or a separate process's internal state. It neither retries
nor changes test deadlines or assertions. The original cause remains unresolved.

Review also exposed inherited `PYTEST_ADDOPTS` selecting away nested pytest cases.
The new worker test and three existing e2e-diagnostics subprocess tests now clear
that variable while preserving their explicit arguments. A controlled parent run
with an inherited nonmatching selector verifies this isolation; this separate
test-harness correction is not established as the Windows CI stall's cause.

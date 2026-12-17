- date: 2026-12-17
- test: `tests/test_smart_router_demo_runner.py::test_runner_limits_stop_sessions_and_write_honest_report`
- kind: caught regression
- PR: pending

New demo subprocesses expected decoded stdout but did not request text mode. Explicit text mode now uses the shared cross-platform UTF-8 defaults for git output, probes and verifier results.

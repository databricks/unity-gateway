- date: 2026-12-17
- test: `tests/test_smart_router_demo_runner.py::test_actual_sigint_reaps_agents_and_writes_partial_report`
- kind: test bug
- PR: #2516

On Windows os.kill(SIGINT) exits the driver without giving it a Python interrupt. Limit the real signal test to POSIX. Portable cancellation and report checks still run on Windows.

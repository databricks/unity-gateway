- date: 2026-12-17
- test: `tests/test_smart_router_demo_runner.py::test_runner_limits_stop_sessions_and_write_honest_report[flags2-5-None-unpriced_usage]`
- kind: caught regression
- PR: #2516

On macOS a child that exited just before cancellation could still be waiting
to be reaped. Signalling its group returned EPERM and obscured the unpriced
usage stop. Reap an exited leader and check for remaining descendants. Preserve
the permission error when the child is still running.

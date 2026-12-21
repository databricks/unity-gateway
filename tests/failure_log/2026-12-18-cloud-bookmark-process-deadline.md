- date: 2026-12-18
- test: `tests/test_cloud.py::test_bookmark_deadline_does_not_leave_a_cli_worker_blocking_exit`
- kind: caught regression
- PR: #2491

A slow bookmark export outlived picker discovery and kept Python alive during thread-pool shutdown.
Each workspace CLI request now receives the discovery time remaining and is terminated at deadline.

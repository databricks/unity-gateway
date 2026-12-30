- date: 2026-12-18
- test: `tests/test_cloud.py::test_cloud_terminal_survives_pipe_eof_and_replays_the_running_screen`
- kind: change detector
- PR: #2491

Terminal exit records now belong to a launch attempt. The test reads the active attempt before
checking the recorded agent status; its reconnect and exit guarantees remain unchanged.

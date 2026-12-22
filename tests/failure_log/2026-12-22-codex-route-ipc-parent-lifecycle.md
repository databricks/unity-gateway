- date: 2026-12-22
- test: `tests/test_codex_route_ipc.py::test_parent_signal_stops_waited_child_and_cleans_private_route_ipc`
- kind: test bug
- PR: #2632

The first subprocess test put its Unix socket under pytest's long temporary path. The socket path
exceeded the platform limit, so the server correctly refused startup. The test now uses `/tmp` for
the private socket directory and keeps its coordination files under pytest's temporary directory.

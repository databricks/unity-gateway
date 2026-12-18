- date: 2026-12-18
- test: `tests/test_cloud.py::test_remote_command_quotes_directory_and_keeps_tty_environment`
- kind: change detector
- PR: #2486

The launch command now checks the client's TERM against the Sandbox's terminfo and exports a
known one, so the script no longer starts with `exec` or carries `TERM=` in the `env` words.
This test and `test_terminal_type_fallback` pinned that layout. They now assert the quoted
directory and the TERM fallback.

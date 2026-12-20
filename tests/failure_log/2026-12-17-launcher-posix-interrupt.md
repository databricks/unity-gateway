- date: 2026-12-17
- test: `tests/test_launcher.py::test_run_child_receives_one_interrupt_from_foreground_group`
- kind: caught regression
- PR: #2477

The retained parent forwarded a second SIGINT to a POSIX child that had already
received the foreground process-group signal. It now forwards only on Windows.
The regression starts real parent and child processes in their own group and checks
that one group interrupt produces one child interrupt and preserves its exit status.

- date: 2026-12-11
- test: `tests/test_metrics.py::test_privileged_command_marks_password_input_wait`
- kind: caught regression
- PR: #2355

Passwordless sudo with a terminal was marked as an interactive wait. Check sudo authorization at execution time before marking the wait.

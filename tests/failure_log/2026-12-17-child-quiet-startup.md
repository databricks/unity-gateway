- date: 2026-12-17
- test: `tests/test_launcher.py::test_run_child_does_not_inherit_quiet_startup`
- kind: caught regression
- PR: #2477

Both inherited and explicit child environments retained `UCODE_QUIET_STARTUP`
when an attached terminal used `run_child`, hiding output in the agent or a later
UG command. The real subprocess check failed in both cases before the fix.
The shared handoff helper now removes that launch-only flag while preserving
other variables and the caller's explicit environment dictionary.

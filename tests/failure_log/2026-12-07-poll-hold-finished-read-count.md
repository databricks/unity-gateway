- date: 2026-12-07
- test: `tests/test_claude_poll_hold.py::test_installed_hook_commands_run_the_poll_entrypoint`
- kind: change detector
- PR: #2106

The test recorded a finished task's read through the recorder and expected the subagent's
poll counters to step to 1. The review fix makes a finished-task read clear the backstop
instead of counting it, so the assertion pinned the old counting detail. The fix was in the
test: the recorder check now records a read of a running task, and the finished-read path is
covered by `test_reading_a_finished_task_lifts_the_backstop_lockout`.

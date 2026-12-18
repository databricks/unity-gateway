- date: 2026-12-18
- test: `tests/test_cloud.py::test_losing_a_concurrent_restart_waits_for_the_sandbox`
- kind: caught regression
- PR: #2491

Two computers restarting the same stopped Sandbox made the loser's `sandbox start` fail, which
ended its resume. The launcher now re-reads the Sandbox state, waits for a start another computer
won, and keeps quota and permission errors. The same change lists a conversation once whatever
terminal ID holds it, asks before opening a local shortcut when saved sessions could not be read,
and restarts a stopped Sandbox for a printed shortcut like the picker does.

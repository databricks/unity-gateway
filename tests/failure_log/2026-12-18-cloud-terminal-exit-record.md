- date: 2026-12-18
- test: `tests/test_cloud.py::test_terminal_state_trusts_only_the_pane_exit_record`
- kind: caught regression
- PR: #2486

`test_probe_only_resumes_after_confirmed_exit` hardcoded a missing tmux socket as proof that
the agent had ended. A killed server or a socket removed from /tmp leaves the agent writing,
and a transcript resume would start a second writer. Resume now needs the exit record the pane
writes, fails closed with a recovery command when the terminal is gone without one, and the test
runs the real probe script against stub tmux and on-disk records instead.

Review follow-ups in the same PR: the probe now checks the live terminal's requirements in a login
shell with the launch's PATH, so it cannot pass where the launch would fall back; a state
directory that exists but is not writable falls back; a launch-time fallback leaves its start
record so a failed run is not deleted as one that never started; and the shortcut a deleted new
Sandbox replaced is restored.

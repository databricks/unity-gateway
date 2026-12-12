- date: 2026-12-12
- test: `tests/test_claude_pty_replay.py::TestOnSubmittedPromptCallback::test_hold_record_is_private_and_removed_at_shutdown`
- kind: caught regression
- PR: #2338

The hold record inherited the process umask and exposed its prompt digest to other users. Atomic publication now uses the existing private writer. A separate regression verifies that a valid route does not fail on an unnecessary second claim publication.

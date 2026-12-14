- date: 2026-12-12
- test: `tests/test_claude_pty_replay.py::TestOnSubmittedPromptCallback::test_failed_release_retires_the_hold_so_the_replay_is_not_owned`
- kind: caught regression
- PR: #2335

A failed release followed by a failed socket unlink left a dead socket and matching digest that still claimed the prompt. Ownership now requires a live listener, and the launcher waits for listening before starting Claude.

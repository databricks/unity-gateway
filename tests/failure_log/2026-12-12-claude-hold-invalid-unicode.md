- date: 2026-12-12
- test: `tests/test_claude_pty_replay.py::TestOnSubmittedPromptCallback::test_invalid_unicode_never_leaves_a_claimed_hold`
- kind: caught regression
- PR: #2335

A lone surrogate could be treated as owned while pending and could leave the hold pending after digest encoding failed. Invalid Unicode is now unowned, and a failed digest passes through the hold's normal failure cleanup.

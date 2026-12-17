- date: 2026-12-15
- test: `tests/test_claude_prompt_budget.py::test_socket_never_blocks_or_replays_after_deadline`
- kind: caught regression
- PR: #2467

The first-prompt socket had no shared deadline, so its hook could wait 25 seconds and a late
reply could block or replay a prompt after the caller resumed. The request now carries its
deadline, and the server discards decisions that arrive after it.

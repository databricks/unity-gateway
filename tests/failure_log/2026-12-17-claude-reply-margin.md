- date: 2026-12-17
- test: `tests/test_claude_prompt_budget.py::test_socket_discards_pick_inside_reply_margin`
- kind: caught regression
- PR: #2467

A pick arriving just before the hook deadline could be replayed after the hook had already
submitted the prompt. The server now reserves a reply margin before accepting a pick.

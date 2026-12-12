- date: 2026-12-12
- test: `tests/test_claude_pty_replay.py::TestOnSubmittedPromptCallback::test_inflight_hold_owns_prompt_until_the_routing_decision`
- kind: caught regression
- PR: #2338

A missing hold record was treated as unowned before and during routing, allowing a parallel hook to route the same prompt. The socket server now publishes pending and in-flight ownership before the router call and records failure if the first attempt cannot be held.

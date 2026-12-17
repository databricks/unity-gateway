- date: 2026-12-15
- test: `tests/test_claude_prompt_budget.py::test_stalled_auth_or_router_is_abandoned_at_the_budget`
- kind: caught regression
- PR: #2467

The prompt route returned a selector's pick without checking its arrival time. The caller now
stops waiting at the deadline and never publishes a result that arrives afterwards.

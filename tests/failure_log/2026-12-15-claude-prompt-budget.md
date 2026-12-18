- date: 2026-12-15
- test: `tests/test_claude_prompt_budget.py::test_stalled_auth_or_router_is_abandoned_at_the_budget`
- kind: caught regression
- PR: #2467

Claude prompt routing allowed up to 20 seconds for selection after authentication. A selector
that ignored its timeout could delay the prompt longer and return a stale pick. Authentication,
attachment resolution, and selection now share a ten-second deadline; a late result is discarded.

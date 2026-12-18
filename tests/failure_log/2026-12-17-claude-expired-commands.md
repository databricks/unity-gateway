- date: 2026-12-17
- test: `tests/test_claude_prompt_budget.py::test_expired_non_routable_prompt_does_not_consume_attempt`
- kind: caught regression
- PR: #2467

An expired command or blank prompt consumed the first-prompt routing attempt. Only a routable
prompt now consumes that attempt, including when its deadline has expired.

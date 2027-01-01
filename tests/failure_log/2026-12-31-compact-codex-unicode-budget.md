- date: 2026-12-31
- test: `tests/test_compact_codex_hook.py::test_routed_codex_hook_keeps_compact_context`
- kind: test bug
- PR: #2829

The Unicode case assumed inline delivery. Require inline text or a read-before-delegation instruction when the encoded path consumes the budget.

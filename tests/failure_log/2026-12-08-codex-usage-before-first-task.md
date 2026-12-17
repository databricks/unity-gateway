- date: 2026-12-08
- test: `tests/test_codex_savings.py::test_usage_report_before_first_task_needs_no_prices_and_updates_after_completion`
- kind: caught regression
- PR: #2237

Codex reported an unavailable estimate before any task completed, even though its
empty accounting was valid. Return an empty report without prices when no completed
or uncertain work exists, still excluding the requesting command. The regression
failed before the fix; it also checks the transition to priced completed usage and
preservation of saved accounting and controls. Separate negative cases retain
suppression for incomplete usage and pending or unobserved children.

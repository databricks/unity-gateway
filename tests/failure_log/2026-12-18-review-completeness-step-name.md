- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_accepts_valid_zero_removals`
- kind: change detector
- PR: #2548

A private offline probe renamed the workflow's completeness step without changing
its behavior. The test helper raised `IndexError` because it extracted Python by
the exact step name and heredoc layout. The workflow now runs `completeness.py`,
copied from the trusted checkout, and the tests call that script directly with
temporary input paths. Existing cases retain coverage of filter failures,
valid zero removals, version checks, current-head evidence and redacted diagnostics.

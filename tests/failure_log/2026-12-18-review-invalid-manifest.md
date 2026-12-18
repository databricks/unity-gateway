- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_retains_diagnostics_for_invalid_manifest`
- kind: caught regression
- PR: #2548

A null or non-object manifest/input raised AttributeError before the workflow
saved its diagnostics and aggregate usage. The step now records the failed head
check and exits unsuccessfully with those diagnostics intact. These cases fail
against the previous workflow. The regression is in `.github/` workflow code.

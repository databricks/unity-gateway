- date: 2026-12-16
- test: `tests/test_skills.py::test_codex_reinjects_after_toggles_or_workflow_changes`
- kind: test bug
- PR: #0

The new regression test updated the installed discovery copy, but the hook reads
the bundled skill entrypoint. Update that fixture's bundle, as the existing Claude
workflow-update test does. Product behavior needed no further change. PR pending.

- date: 2026-12-19
- test: `tests/test_cloud.py::test_resume_after_incomplete_onboarding_fails_without_creating`
- kind: caught regression
- PR: pending

Direct calls to the cloud launcher can omit Click metadata. Reading the default prompt
marker unconditionally raised AttributeError before launch. Missing metadata now keeps
the explicitly selected agent.

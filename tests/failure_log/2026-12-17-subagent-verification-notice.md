- date: 2026-12-17
- test: `tests/test_subagent_audit.py::test_successful_spawn_verification_is_reported_once`
- kind: caught regression
- PR: #2288

A spawn result and a later start could each display the verified model. The audit
now records whether the decision was already verified while holding its file lock.
Both event orders, missing result models and duplicate results are covered.

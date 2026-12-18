- date: 2026-12-18
- test: `tests/test_smart_router_feedback.py::test_omni_switch_does_not_commit_a_failed_transition`
- kind: caught regression
- PR: https://github.com/databricks/unity-gateway/pull/2432

A denied routing-control write in Omnigent requested native command approval,
which its switch cannot provide. Pass the launch environment to the shared writer
so it directs the user to launcher access instead. The extended test fails before
the fix and verifies that routing stays on and the observation is not committed.

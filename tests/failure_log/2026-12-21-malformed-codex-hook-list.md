- date: 2026-12-21
- test: `tests/test_published_agent_config.py::TestOrdinaryCodexNativeConfig::test_invalid_workspace_hooks_leave_last_policy_intact`
- kind: caught regression
- PR: #2611

An invalid hook list escaped elevated ordinary configure as a raw ValueError. Configure now reports the invalid setting before replacing the machine policy.

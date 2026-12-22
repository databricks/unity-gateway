- date: 2026-12-22
- test: `tests/test_published_agent_config.py::TestOrdinaryCodexNativeConfig::test_unprivileged_configure_preserves_admin_hook_restrictions`
- kind: caught regression
- PR: #2632

The new `features.hooks = false` refusal was placed in the shared hook-merging helper, so ordinary published-config reconciliation rejected the existing administrator policy. Keep the refusal scoped to the privileged provisioning command; reconciliation continues preserving the disabled setting and existing hooks.

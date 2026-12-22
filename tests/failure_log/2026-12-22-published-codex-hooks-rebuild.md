- date: 2026-12-22
- test: `tests/test_published_agent_config.py::test_published_codex_hooks_rebuild_from_current_admin_config`
- kind: caught regression
- PR: #2632

The new `features.hooks = false` refusal was placed in the shared hook-merging helper, breaking rebuilds from published admin config even though that setting must be preserved. Keep the refusal scoped to the privileged provisioning command; the published-config path may compose hook definitions while leaving the administrator's explicit disablement intact.

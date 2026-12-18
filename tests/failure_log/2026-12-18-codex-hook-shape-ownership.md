- date: 2026-12-18
- test: `tests/test_codex_admin_hooks.py::test_recorded_old_hook_shape_is_removed_without_touching_admin_policy`, `tests/test_published_agent_config.py::test_published_disable_defers_hook_policy_and_journal_then_applies`, `tests/test_published_agent_config.py::test_published_revert_keeps_external_hook_policy`
- kind: caught regression
- PR: #2495

Ownership validation and removal depended on current hook definitions, stranding older
shapes. Cleanup now uses protected recorded groups and journals exact retiring definitions.
Published disable honors requirements deferral for both policy and journal; published revert
retains external hook policy. Tests cover retry, revert, trust restrictions, and normal reapply.

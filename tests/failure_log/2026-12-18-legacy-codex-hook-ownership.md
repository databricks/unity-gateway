- date: 2026-12-18
- test: `tests/test_published_agent_config.py::TestLegacyCodexHooks::test_legacy_native_hook_survives_reconfigure_then_is_withdrawn`
- kind: caught regression
- PR: #2231

A managed reconfigure after v0.2.6 left an unchanged native hook on disk but
forgot its ownership, so a later policy removal left it behind. Recover exact
legacy hooks from the saved workspace policy and recorded requirements path.

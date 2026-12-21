- date: 2026-12-21
- test: `tests/test_codex_admin_hooks.py::test_managed_wait_hook_dispatches_timeout_clamp`
- kind: caught regression
- PR: #2495

Managed sessions omitted the wait-agent timeout clamp introduced on main. The managed policy now provisions the same clamp and keeps older owned policy shapes eligible for upgrade and revert.

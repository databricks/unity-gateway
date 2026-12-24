- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_native_model_notice_and_project_trust_writes_do_not_break_controls`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

Comparing all native settings rejected normal model, reasoning effort, notice and project-trust writes. These known native preferences no longer invalidate a binding; provider, hook, catalog, metadata and policy checks remain strict, and project provider files are checked every turn.

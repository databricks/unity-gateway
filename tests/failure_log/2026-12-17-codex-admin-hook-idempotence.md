- date: 2026-12-17
- test: `tests/test_codex_admin_hooks.py::test_provision_update_revert_preserve_foreign_policy`
- kind: caught regression
- PR: not opened

Repeated provisioning serialized an unchanged policy again, accumulating TOML whitespace.
Skip policy and ownership writes when both effective documents are unchanged.

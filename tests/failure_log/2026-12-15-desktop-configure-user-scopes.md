- date: 2026-12-15
- test: `tests/integration/test_ug_configure_scope.py::test_ug_configure_scope_codex`
- kind: change detector
- PR: #2231

Per-user configure now attaches the Desktop catalog. Allow only that exact owned reference; require all other parsed settings and the original comment unchanged. Managed-file existence, content and launch preservation checks remain; global configure still leaves the user file untouched.

- date: 2026-12-15
- test: `tests/test_agent_codex.py::TestCodexRevertLegacySharedConfig::test_strips_ucode_app_catalog_reference`
- kind: caught regression
- PR: #2231

The shortened restart notice omitted the actionable remote daemon command. Restore `codex app-server daemon restart` in the concise advice.

- date: 2026-12-15
- test: `tests/test_agent_codex.py::TestCodexAppCatalog::test_custom_provider_keeps_its_own_model_discovery`
- kind: caught regression
- PR: #2231

Removing an old UG catalog under a foreign provider no longer included the remote daemon restart command. Restore the actionable command without changing provider preservation.

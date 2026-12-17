- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_preview_custom_codex_service_needs_no_credentials`
- kind: caught regression
- PR: #2231

An intermediate implementation passed an authentication callback to offline previews. It no longer does.

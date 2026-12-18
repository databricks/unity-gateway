- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_preview_codex_provider_draft_needs_no_credentials`
- kind: caught regression
- PR: #2420

A Codex-only provider draft requested a cached credential during
`ug configure --global --dry-run --from-file`. The preview can render the
Codex gateway URL and default model offline. Provisioning validates the provider.

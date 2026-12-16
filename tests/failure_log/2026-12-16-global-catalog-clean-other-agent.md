- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_codex_only_configure_cleans_existing_claude_auto`
- kind: change detector
- PR: #2231

The privileged-writer fixture supplies workspace inventory before the agent cleanup.

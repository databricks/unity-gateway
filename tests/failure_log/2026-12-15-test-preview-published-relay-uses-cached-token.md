- date: 2026-12-15
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_preview_published_relay_uses_cached_token_without_reauth`
- kind: test bug
- PR: #2420

The test required the Desktop preview adapter to remain untouched, but dry-run intentionally calls that adapter to render a preview. Removed the unrelated assertion; the machine-file write assertion remains.

- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_static_catalog_reuses_configure_credentials`
- kind: caught regression
- PR: #2231

An intermediate change passed a new keyword on the static catalog path. The existing call stays unchanged.

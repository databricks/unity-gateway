- date: 2026-12-22
- test: `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_codex_smart_router_usage`
- kind: test bug
- PR: https://github.com/databricks/unity-gateway/pull/2654

The latest-agent CUJ job did not install Copilot, but CUJ9's shared source-contract fixture requires it even for Codex cases. Install the resolved latest Copilot version alongside the other CLIs, as the dedicated CUJ job already does.

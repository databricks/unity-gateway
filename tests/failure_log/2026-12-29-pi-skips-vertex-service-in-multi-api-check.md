- date: 2026-12-29
- test: `tests/test_databricks.py::TestServiceUsableForTool::test_multi_api_agents_skip_custom_providers[pi]` (formerly the `gemini_enterprise-pi` case of `test_multi_api_agents_skip_other_provider_types`)
- kind: change detector
- PR: pending

The parametrized test expected Pi to refuse a `gemini_enterprise` service along with custom providers. Pi now accepts Vertex services, so the case was split: custom providers are still refused for every multi-API tool, and a new test checks that only Pi takes a Vertex service.

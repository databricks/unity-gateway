- date: 2026-12-30
- test: `tests/test_databricks.py::TestServiceUsableForTool::test_only_pi_takes_a_vertex_service[opencode]` and `[kilo]`; `tests/test_managed_setup.py::TestProviderServiceSupport::test_only_pi_supports_a_vertex_service[opencode]` and `[kilo]`
- kind: change detector
- PR: #2832

The test listed `ug opencode` and `ug kilo` among the agents that can't use a Gemini Enterprise
service. Both now call that service's Gemini models on generateContent, as Pi does, so the test,
renamed `test_generate_content_agents_take_a_vertex_service`, checks that OpenCode, Kilo and Pi
take one. The managed-setup test, renamed `test_generate_content_agents_support_a_vertex_service`,
checks the same for `supports_provider_service`.

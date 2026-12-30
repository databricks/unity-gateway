- date: 2026-12-30
- test: `tests/test_provider_models.py::TestUnusable::test_a_vertex_service_is_refused_except_by_pi` and `tests/test_provider_models.py::TestGeminiGenerateContent::test_a_declared_generate_content_api_is_only_for_pi_on_vertex`
- kind: change detector
- PR: #2832

Both tests expected OpenCode and Kilo to skip a Vertex service's generateContent models. They now
call them through `@ai-sdk/google`, so the refusal test is gone, the Pi-only start test runs for
every agent, and the declared-API test, renamed
`test_a_declared_generate_content_api_is_only_for_a_vertex_service`, expects generateContent for
OpenCode and Kilo on Vertex and still none on Bedrock.

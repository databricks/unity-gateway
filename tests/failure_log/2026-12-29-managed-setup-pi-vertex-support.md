- date: 2026-12-29
- test: `tests/test_managed_setup.py::TestProviderServiceSupport::test_multi_api_agents_support_claude_and_gpt_providers[pi]`
- kind: change detector
- PR: pending

The test asserted that Pi does not support a `gemini_enterprise` service. Pi now supports Vertex services, so its Gemini models are called on generateContent. The Vertex refusal is now asserted for OpenCode and Kilo only, and a new test asserts Pi's support.

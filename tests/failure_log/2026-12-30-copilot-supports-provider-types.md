- date: 2026-12-30
- test: `tests/test_managed_setup.py::TestProviderServiceSupport::test_copilot_supports_anthropic_openai_bedrock_and_foundry`
- kind: change detector
- PR: #2815

The test checked that `ug copilot` refuses a Gemini Enterprise service. Copilot now uses that
service's Gemini API models on Chat Completions, so the test, renamed
`test_copilot_supports_anthropic_openai_bedrock_foundry_and_gemini_enterprise`, expects it to be
supported and checks a custom service, which Copilot still refuses.

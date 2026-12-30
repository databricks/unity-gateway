- date: 2026-12-30
- test: `tests/test_databricks.py::TestListModelProviderServices::test_claude_includes_anthropic_and_usable_bedrock`, `tests/test_databricks.py::TestResolveProviderService::test_wrong_type_rejected`, `tests/test_databricks.py::TestServiceUsableForTool::test_claude_still_rejects_gemini_enterprise` (formerly `test_claude_still_rejects_azure_openai`), `tests/test_databricks.py::TestModelProviderServicesCache::test_one_call_serves_every_agent`, `tests/test_managed_setup.py::TestProviderServiceSupport::test_claude_supports_openai_and_azure_openai` (formerly `test_claude_does_not_support_openai`)
- kind: change detector
- PR: #2833

These tests pinned that Claude Code refuses OpenAI and Azure OpenAI services. Claude now takes
those provider types, because the gateway translates Messages for their catalog-approved models,
which is the intended behavior. The listings now include the OpenAI service, the wrong-type case
asks Gemini to use the OpenAI service, the refusal case uses a Gemini Enterprise service, which
Claude still refuses, and the support check asserts both new types.

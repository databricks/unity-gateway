- date: 2026-12-30
- test: `tests/test_databricks.py::TestServiceUsableForTool::test_claude_takes_a_gemini_enterprise_service` (formerly `test_claude_still_rejects_gemini_enterprise`), `tests/test_managed_setup.py::TestProviderServiceSupport::test_claude_does_not_support_github_copilot` (formerly `test_claude_does_not_support_gemini_enterprise`), `tests/test_model_tests_runner.py::test_ugs_refusal_of_a_provider_is_quoted_and_not_retried` (its three `claude` cases)
- kind: change detector
- PR: #2838

These tests pinned that Claude Code refuses Gemini Enterprise services. Claude now takes that
provider type, because the gateway translates Messages for its catalog-approved models, which is
the intended behavior. The support checks now assert the new type, and the refusal cases use a
GitHub Copilot service, which Claude still refuses.

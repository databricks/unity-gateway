- date: 2026-12-30
- test: `tests/test_databricks.py::TestResolveProviderService::test_codex_requires_responses_targets`,
  `tests/test_databricks.py::test_codex_provider_targets_use_responses_metadata_not_names`
- kind: change detector
- PR: #TBD

Both tests expected Codex to take only OpenAI Responses targets on an Amazon Bedrock or Bedrock
Mantle service. The gateway now translates Codex's Responses to Anthropic Messages and Chat
Completions on those services, so Bedrock moves out of these two tests' provider lists, unchanged
for the other providers, and into new tests that expect Messages and Chat targets to count.

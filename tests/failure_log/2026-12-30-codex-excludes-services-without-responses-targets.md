- date: 2026-12-30
- test: `tests/test_databricks.py::TestListModelProviderServices::test_codex_excludes_services_without_responses_targets`
- kind: change detector
- PR: #2835

Codex used to take only targets declared with OpenAI Responses, so the test expected the Anthropic
service to be left out. The gateway now translates Codex's Responses to Anthropic Messages for an
Anthropic service's Messages targets, so Codex lists that service too and the test expects it.

#2841: Codex now also takes a Bedrock service's Messages and Chat targets, so the test expects
the Bedrock service with Claude targets as well.

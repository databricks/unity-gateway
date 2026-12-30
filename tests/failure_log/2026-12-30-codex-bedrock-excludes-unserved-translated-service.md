- date: 2026-12-30
- test: `tests/test_databricks.py::TestListModelProviderServices::test_codex_excludes_services_without_responses_targets`
- kind: change detector
- PR: #2841

Codex discovery keeps a Bedrock service's Messages target only while the gateway's Codex listing
serves that model. The test's stub answered every request with the service payload, so the listing
had no models and the Bedrock service was hidden. The stub now answers the Codex listing with the
Bedrock Messages model; the expected service names are unchanged.

- date: 2026-12-30
- test: `tests/test_databricks.py::TestResolveProviderService::test_codex_takes_bedrock_targets_the_gateway_translates`
- kind: change detector
- PR: #2841

Codex discovery now asks the gateway's Codex listing about a Bedrock service whose only compatible
targets are Messages or Chat Completions targets, and offers it only when the listing serves that
target. The test's stub answered every request with the service payload, so the listing had no
models and the service was hidden. The stub now answers the Codex listing with the declared target;
the assertions are unchanged.

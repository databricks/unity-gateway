- date: 2026-12-07
- test: `tests/test_databricks.py::TestDiscoverClaudeModels::test_lists_all_anthropic_model_ids_without_legacy_validation`
- kind: change detector
- PR: #2175

The test asserted every private transport argument. The request is now prepared before sending so the catalog can retain its identity; the test still checks the URL and retry behavior.

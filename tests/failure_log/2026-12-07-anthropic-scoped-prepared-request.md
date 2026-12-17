- date: 2026-12-07
- test: `tests/test_databricks.py::TestDiscoverClaudeModels::test_lists_anthropic_display_names_with_model_ids`
- kind: change detector
- PR: #2175

The test asserted every private transport argument. The request is now prepared before sending; the test checks the actual scoped request headers as well as the existing catalog metadata.

- date: 2026-12-07
- test: `tests/test_databricks.py::TestDiscoverClaudeModels::test_lists_all_anthropic_model_ids_without_legacy_validation`, `tests/test_databricks.py::TestDiscoverClaudeModels::test_lists_anthropic_display_names_with_model_ids`
- kind: change detector
- PR: #2175

These cases expected a prepared request argument after the HTTP helpers returned to their original URL, token and headers contract. They now assert the same URL, credentials, Accept and scope headers through the existing headers argument. Model metadata assertions are unchanged.

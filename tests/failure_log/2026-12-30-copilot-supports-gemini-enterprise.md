- date: 2026-12-30
- test: `tests/test_databricks.py::TestResolveProviderService::test_copilots_supported_list_leaves_out_github_copilot`
- kind: change detector
- PR: #2815

The test used a Gemini Enterprise service as its example of a provider type `ug copilot` refuses.
Copilot now uses a Gemini Enterprise service's Gemini API targets on Chat Completions, so the test
uses a custom service instead, which Copilot still refuses.

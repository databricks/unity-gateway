- date: 2026-12-07
- test: `tests/test_opencode_family_models.py::TestExplicitModel::test_selectors_that_pass_through[databricks-openai/gpt-5-ucode.agents.opencode]`
- kind: change detector
- PR: #2205

The case pinned that `databricks-openai/gpt-5` passed through unchecked because ug did not manage
that provider. ug now manages `databricks-openai`, so a selector naming a model the provider does
not list is rejected like the other managed providers. The case moved to
`test_managed_provider_with_a_model_it_does_not_list`. The Kilo case
(`[databricks-openai/gpt-5-ucode.agents.kilo]`) failed the same way.

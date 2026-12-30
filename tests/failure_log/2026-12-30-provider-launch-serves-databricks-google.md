- date: 2026-12-30
- test: `tests/test_managed_resolve.py::test_a_provider_services_list_is_not_sorted_by_model_name`, `test_a_provider_services_list_of_only_unknown_models_is_kept` and `test_a_provider_services_whole_service_entry_lists_no_model_it_allows`; the `ProviderModels` fixtures in `tests/test_agent_kilo.py`, `tests/test_agent_opencode.py` and `tests/test_opencode_family_overlay.py`
- kind: change detector
- PR: #2832

A provider launch now writes a Vertex service's Gemini models under `databricks-google`, so that
provider gets the admin's list for the service like the others that serve it, instead of an empty
one. The fixtures built `ProviderModels` without the Gemini base URL that
`resolve_provider_models_by_api` always sets, and the overlay now reads it.

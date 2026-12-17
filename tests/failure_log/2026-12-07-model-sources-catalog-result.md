- date: 2026-12-07
- test: `tests/test_model_sources.py::TestSchemaWildcardOutcomes::test_a_schema_with_no_models_is_empty_not_an_error[claude]`
- kind: change detector
- PR: #2175

The fixture returned the old private catalog-helper result shape. It now includes the request identity while retaining the empty-catalog assertions.

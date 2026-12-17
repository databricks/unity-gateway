- date: 2026-12-15
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::test_case_08_configured_codex_uses_default_models`
- kind: change detector
- PR: #2231

The broad no-catalog-file assertion also rejected the intentional Desktop catalog. Require that exact file/reference, a retained native GPT menu and discovered hosted models, while still forbidding CLI model/effort/catalog overrides or additional scoped catalogs.

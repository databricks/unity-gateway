- date: 2026-12-09
- test: `tests/e2e_cuj/test_cuj3_models.py::TestCatalogDiscovery::test_catalog_discovery_codex_smart_router_usage`
- kind: test bug
- PR: #2247

The historical routed test left its interposer log in a class-scoped session shared
with later unrouted cases, making their no-routing assertions fail. Its replacement,
`tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`,
uses an isolated session and the unmanaged workspace's supported hosted-child catalog.
The earlier custom-child catalog's routing rejection remains outside this coverage;
the replacement establishes custom-main billing with hosted children only.

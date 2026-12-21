- date: 2026-12-18
- test: `tests/test_databricks.py::TestDiscoverModelServices::test_forbidden_listing_falls_back_to_gateway_model_listing`
- kind: change detector
- PR: #2530

The test expected a workspace-only lookup to miss a gateway listing. Catalog consumers now
supply their credential and can reuse its listing, while another credential still misses.

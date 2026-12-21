- date: 2026-12-18
- test: `tests/test_databricks.py::TestDiscoverModelServices::test_gateway_listing_does_not_serve_another_credential`
- kind: change detector
- PR: #2530

The test expected a workspace-only lookup to miss a gateway listing. It now checks that a
credential-aware lookup returns the scoped listing only for the matching credential.

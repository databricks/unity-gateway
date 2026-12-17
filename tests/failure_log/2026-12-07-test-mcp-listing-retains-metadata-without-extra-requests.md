- date: 2026-12-07
- test: `tests/test_catalog_browsing.py::test_mcp_listing_retains_metadata_without_extra_requests`
- kind: change detector
- PR: #2190

The fixture included a service with `config.connection.status: FAILED`, a field shape the API
never returns, and expected the dead listing filter to drop it. Removing that filter made the
service appear in the result. The entry was removed from the fixture; the test still checks
parent filtering, metadata retention and that no extra requests are made.

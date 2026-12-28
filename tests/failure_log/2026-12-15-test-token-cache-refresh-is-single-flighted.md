- date: 2026-12-15
- test: `tests/test_gateway_proxy.py::TestTokenCache::test_refresh_is_single_flighted`
- kind: change detector
- PR: #2430

The test pinned forced refreshes in its expected call list. The single-flight guarantee it checks is unchanged: ten concurrent readers still share one refresh. The expected list now shows the non-forced refresh.

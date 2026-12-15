- date: 2026-12-15
- test: `tests/test_gateway_proxy.py::TestTokenCache::test_near_expiry_can_force_refresh`
- kind: change detector
- PR: #2427

This test asserted that a near-expiry refresh forces a CLI refresh, which is the behavior the change removes so proxies stop spending the refresh token. It is now `test_near_expiry_refresh_is_not_forced`, which asserts the non-forced refresh, and `test_rejected_token_refresh_is_forced` covers the forced path that remains for a rejected token.

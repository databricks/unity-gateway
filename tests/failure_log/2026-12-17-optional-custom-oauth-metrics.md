- date: 2026-12-17
- test: `tests/test_custom_oauth.py::TestCustomClientToken::test_attachment_price_refresh_never_opens_custom_oauth_login`
- kind: caught regression
- PR: #2477

Missing or revoked SDK credentials during optional price refresh were reported as
terminal token-fetch failures. Noninteractive SDK fetches now mark recovery through
fallback, matching the CLI path. The existing refresh test checks the recorded
failure classification while preserving the no-login and no-output assertions.

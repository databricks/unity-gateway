- date: 2026-12-17
- test: `tests/test_custom_oauth.py::TestCustomClientToken::test_attachment_price_refresh_never_opens_custom_oauth_login`
- kind: caught regression
- PR: #2477

The optional price refresh opened browser consent and printed sign-in prompts from
a daemon thread when custom OAuth credentials were missing or revoked. It now
disables re-auth while preserving the configured SDK or CLI identity. Valid cached
credentials and successful SDK token refreshes still retrieve prices; unavailable
credentials leave the native terminal alone.

- date: 2026-12-17
- test: `tests/test_agent_copilot.py::TestTokenProvider::test_uses_custom_oauth_when_configured`
- kind: change detector
- PR: #2477

The custom OAuth fake rejected the shared helper's new `allow_reauth` argument
on Linux and Windows. Match the helper's default and assert that foreground
Copilot authentication still permits re-authentication. Product code is unchanged.

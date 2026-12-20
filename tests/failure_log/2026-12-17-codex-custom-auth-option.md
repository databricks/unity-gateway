- date: 2026-12-17
- test: `tests/test_agent_codex.py::TestCodexLaunch::test_provider_discovery_uses_custom_oauth_token`
- kind: change detector
- PR: #2477

The custom-auth fake rejected the new optional re-auth keyword. It now accepts the
option and verifies that foreground discovery still permits re-authentication.
The selected client, profile, scopes and token assertions remain unchanged.

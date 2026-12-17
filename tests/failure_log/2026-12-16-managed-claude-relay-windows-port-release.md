- date: 2026-12-16
- test: `tests/test_gateway_proxy_integration.py::TestRelayedProxyEndToEnd::test_managed_claude_relay_binds_only_the_provisioned_port_for_the_session`
- kind: test bug
- PR: #2420

On Windows the final connection probe timed out after the relay had forwarded the retry. The test now waits until a new listener can bind to the same port using the relay's platform-specific socket options.

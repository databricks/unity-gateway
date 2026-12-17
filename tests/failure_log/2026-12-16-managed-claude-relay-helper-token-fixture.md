- date: 2026-12-16
- test: `tests/test_gateway_proxy_integration.py::TestRelayedProxyEndToEnd::test_managed_claude_relay_binds_only_the_provisioned_port_for_the_session`
- kind: change detector
- PR: #2420

The test supplied credentials and a port only to the launcher after the managed
relay moved into a child process. The helper now receives a test token command
and the occupied port. The test still requires the retry to carry a fresh token
and requires the port to close after the launcher releases its lease.

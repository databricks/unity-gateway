- date: 2026-12-14
- test: `tests/test_cloud.py::test_ssh_endpoint_keeps_cli_routing_and_host_key_policy`
- kind: change detector
- PR: #2400

The test pinned the exact ProxyCommand string. The CLI tunnel's stderr now goes to a per-run log through `2>>`, so the assertion checks the CLI command prefix, the redirect into the run log and that argv carries the same value. The routing and host-key policy it guards is unchanged.

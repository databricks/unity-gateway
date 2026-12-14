- date: 2026-12-14
- test: `tests/test_cloud.py::test_ssh_endpoint_keeps_cli_routing_and_host_key_policy`
- kind: test bug
- PR: #2344

On the Windows runner the shared `ssh -G` fixture printed `identityfile /home/u/.ssh/...`, which
is not an absolute path there (no drive), so `ssh_endpoint` rejected it and about 30 launch tests in
`tests/test_cloud.py` failed with "Could not resolve Sandbox SSH settings" with no product change.
The fixture now builds the identity path with `Path(...).absolute()`, which is the same string on
Linux and macOS and a drive-qualified path on Windows. Not verified on a Windows runner here.

- date: 2026-12-28
- test: `tests/test_e2e.py::TestPiLaunch::test_launch_pi_per_model`
- kind: test bug
- PR: #2709

Every Pi case failed with `Error: Unknown option: --no-mcp` on a host with Pi 0.74.0.
`run_pi_validation` (added in #2381) always appended `--no-mcp`, which Pi introduced in
1.0.4. `ug pi` itself never passes the flag. The helper now adds
`--no-mcp` only when the Pi under test reports 1.0.4 or newer (or an unparseable version);
older Pi has no MCP outside extensions, which `--no-extensions` already disables.
A completed live reply on Pi 0.74.0 has not been verified yet.

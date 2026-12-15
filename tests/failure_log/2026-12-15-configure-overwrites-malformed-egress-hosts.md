- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_configure_refuses_malformed_cowork_egress_hosts`
- kind: caught regression

Reconfigure silently replaced a profile containing an invalid
`coworkEgressAllowedHosts` value. Configure now refuses the update so it cannot
discard a setting it cannot safely preserve.

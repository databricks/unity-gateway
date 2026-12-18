- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_configure_skips_malformed_cowork_egress_hosts`
- kind: caught regression
- PR: #2424

An invalid `coworkEgressAllowedHosts` value could block a workspace switch. Configure now warns,
skips that malformed preference, and writes the current workspace profile.

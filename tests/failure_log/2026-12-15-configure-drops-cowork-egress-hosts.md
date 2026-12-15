- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_reconfigure_preserves_cowork_egress_hosts_across_workspace_changes`
- kind: caught regression
- PR: #2424

Reconfigure rebuilt the reserved Desktop profile and dropped the user's
`coworkEgressAllowedHosts` list, including the explicit empty list. The profile
writer now retains a valid list without adding hosts. It skips malformed values with a warning
while applying the current workspace configuration.

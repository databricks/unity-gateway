- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_reconfigure_preserves_cowork_egress_hosts_for_same_workspace`
- kind: caught regression
- PR: #2424

Repeated configure rebuilt the reserved Desktop profile and dropped the user's
`coworkEgressAllowedHosts` list, including the explicit empty list. The profile writer now retains
a valid list for the same workspace without adding hosts. Workspace changes clear it; malformed
values are skipped with a warning while applying the current workspace configuration.

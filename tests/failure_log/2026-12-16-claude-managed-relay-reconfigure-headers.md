- date: 2026-12-16
- test: `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_global_reconfigure_replaces_only_ug_owned_relay_headers`
- kind: caught regression
- PR: #2420

Changing providers with `ug configure --global` rejected the route headers from the
previous run. Configure now compares them with UG's last write before replacing them.
Admin edits, malformed headers and credential headers still block the write.

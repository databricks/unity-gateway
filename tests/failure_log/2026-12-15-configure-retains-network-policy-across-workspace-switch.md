- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_workspace_switch_drops_network_preferences_and_refreshes_owned_fields`
- kind: caught regression
- PR: #2424

Repeated configure carried network preferences from the prior workspace into the new profile.
Configure now retains egress hosts, browser domains, and proxy URL only when the gateway URL and
workspace selector headers still identify the same workspace.

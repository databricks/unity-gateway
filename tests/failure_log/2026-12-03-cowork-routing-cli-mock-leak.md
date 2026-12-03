- date: 2026-12-03
- test: `tests/test_cowork_routing.py::test_cli_controls_without_workspace_skills_or_connectors`, `tests/test_cowork_routing.py::test_managed_routing_defaults_and_explicit_workspace_controls`, `tests/test_cowork_routing.py::test_configure_switch_keeps_workspace_routing_preferences`
- kind: test bug
- PR: #2059

The CLI test fixture's `patch` context exited before a test-local `monkeypatch`, which then restored the fixture's stale `save_state` mock into the CLI module. Cowork commands consequently did not persist routing controls when scheduled after affected CLI tests. The fixture now shares the monkeypatch undo stack, and an isolated subprocess checks the original CLI-then-Cowork sequence.

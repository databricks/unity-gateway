- date: 2026-12-04
- test: `tests/test_cli.py::TestSubcommandRouting::test_auto_version_survives_materialization_and_does_not_leak`, `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_reconfigure_without_auto_version_removes_auto_picker`
- kind: change detector
- PR: #2115

The requested default-preset change intentionally disables Auto and savings.
Seventeen cases still expected Auto on a subsequent default launch or an Auto picker
after reconfiguring without a selector. Update those expectations to the new default
contract, retaining environment restoration and complete picker-cleanup assertions.
Explicit Auto presets remain covered, including Codex's Auto launch journey.

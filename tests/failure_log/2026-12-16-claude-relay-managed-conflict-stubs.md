- date: 2026-12-16
- test: `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_relayed_skips_managed_write`, `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_relayed_without_a_provider_is_marked_cli_only`
- kind: change detector
- PR: #2420

The tests stubbed the conflict checker with a one-argument lambda. Their existing managed-file
fixture already provides an empty file state, so both now exercise the real conflict check.

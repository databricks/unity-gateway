- date: 2026-12-15
- test: `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_global_relay_stays_fixed_on_fresh_launch_after_scope_resets`
- kind: caught regression
- PR: #2420

A fresh developer state recognized the trusted machine fixed-relay URL but rejected the generated `ANTHROPIC_CUSTOM_HEADERS` because it had no per-user ownership snapshot. Compare the trusted file's headers with the current rendered policy before allowing them, and keep provider/workspace mismatches and credential headers as conflicts.

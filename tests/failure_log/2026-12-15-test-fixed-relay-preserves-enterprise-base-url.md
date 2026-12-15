- date: 2026-12-15
- test: `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_global_relay_stays_fixed_on_fresh_launch_after_scope_resets[changed-base-url-False]`
- kind: test bug
- PR: #2420

The regression correctly rejected a changed enterprise base URL, but its expected error omitted the `env.` path component. The assertion now matches the actual managed-setting path reported by the CLI.

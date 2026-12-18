- date: 2026-12-16
- test: `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_global_relay_stays_fixed_on_fresh_launch_after_scope_resets[request-tags-added-after-provisioning-True-True]`
- kind: caught regression
- PR: #2420

Claude Code request tags can be set per launch after the fixed relay was provisioned. The relay compatibility check treated that optional attribution header as a provider-routing change and blocked launch. Fixed relay header comparisons now ignore request tags while the launch still includes the configured request-tags header.

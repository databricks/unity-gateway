- date: 2026-12-15
- test: `tests/test_cli.py::TestSubcommandRouting::test_bare_launch_keeps_a_known_version_over_managed_smart_routing`
- kind: caught regression
- PR: #2414

A Genie PAT check was placed in the root callback instead of configure. Moving it into configure restores the original launch path and rejects invalid setup before writes.

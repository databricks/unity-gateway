- date: 2026-12-30
- test: `tests/test_smart_routing_config.py::test_retired_compact_selectors_are_unknown_but_enabled_launch_selects_default`
- kind: change detector
- PR: #2829

The retired selectors now resolve to v3 on plain launches. The test checks the aliases and their v3 capabilities instead of expecting an unknown selector.

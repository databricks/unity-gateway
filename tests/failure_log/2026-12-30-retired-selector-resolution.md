- date: 2026-12-30
- test: `tests/test_smart_routing_config.py::test_retired_compact_selectors_are_unknown_but_enabled_launch_selects_default`
- kind: test bug
- PR: #0000

The new test incorrectly expected the pure resolver to retain an unknown selector. It now checks the no-op application path and the enabled-launch default.

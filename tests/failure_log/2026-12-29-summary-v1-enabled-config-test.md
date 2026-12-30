- date: 2026-12-29
- test: `tests/test_smart_routing_config.py::test_enabled_version_keeps_a_known_version`
- kind: change detector
- PR: #2784

The v1 Claude preset now materializes its launch-only summary flag in addition to the routing keys. The expected environment now includes that flag and its ownership marker for v1 only.

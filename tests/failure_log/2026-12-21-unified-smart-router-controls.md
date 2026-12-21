- date: 2026-12-21
- test: `tests/test_cowork_routing.py::test_unified_smart_router_controls_cowork`
- kind: test bug
- PR: pending

The new test expected a lowercase sentence fragment despite the CLI capitalizing it.
It now checks that unavailable targets are named instead of their message casing.

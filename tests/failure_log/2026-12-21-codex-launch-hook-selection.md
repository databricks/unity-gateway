- date: 2026-12-21
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_codex_smart_routing_launch_dispatches_to_v2`
- kind: change detector
- PR: #2611

The handoff assertion listed every routing argument. It now includes the managed hook selection that the launcher validates before choosing between ordinary and routed startup.

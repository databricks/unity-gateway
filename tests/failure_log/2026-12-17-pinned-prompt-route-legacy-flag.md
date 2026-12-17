- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_pinned_and_headless_launches_wait_for_no_prompt_route_rates`
- kind: caught regression
- PR: #2475

The launch-shape gate must disable both revision capabilities and the transitional legacy prompt flag on pinned or headless launches. Clear that flag in the launch predicate's local environment copy. The matrix covers forwarded models, launch models, print/exec, config-model overrides, and profiles for both harnesses.

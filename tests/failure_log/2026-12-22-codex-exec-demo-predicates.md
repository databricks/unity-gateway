- date: 2026-12-22
- test: `tests/test_smart_router_demo_session_integrity.py::test_real_codex_predicates_allow_supported_headless_task_shapes`, `tests/test_smart_router_demo_session_integrity.py::test_app_server_and_exec_are_routing_candidate_shapes`
- kind: change detector
- PR: #2650

The exec routing change intentionally admits supported native headless tasks.
These shared-predicate checks still expected every exec invocation to be
unrouted. They now exercise a supported Engineering preset. The demo's separate
uncontrolled-manifest refusal and routing-evidence checks remain enforced.

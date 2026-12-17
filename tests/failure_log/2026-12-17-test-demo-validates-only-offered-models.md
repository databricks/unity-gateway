- date: 2026-12-17
- test: `tests/test_smart_router_demo_gateway.py::test_preflight_validates_session_workspace_expected_union_once`
- kind: change detector
- PR: #2516

The old check required a combined inventory that exceeds the gateway limit. Check the actual offered set instead.

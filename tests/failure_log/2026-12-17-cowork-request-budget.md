- date: 2026-12-17
- test: `tests/test_cowork_routing.py::test_hook_routes_preserves_assignment_and_records_model`
- kind: change detector
- PR: #2475

Revision-gate I/O now consumes part of the routing request budget. Check that the request has a positive timeout no greater than its original budget, rather than requiring the full budget after that work.

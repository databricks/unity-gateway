- date: 2026-12-07
- test: `tests/test_smart_router_logs_cli.py::test_overview_shape_and_order`, `test_decision_hit_returns_full_record`, `test_record_route_validation_lists_it_beside_decisions`
- kind: change detector
- PR: #2109

Exact JSON equality assertions rejected additive decoded display-name fields in log reader
responses. The updated contracts check the new fields and retain every raw record field,
candidate ID and validation reason. History remains unchanged. Python now owns decoding
for the Claude pane, removing its separate alias decoder; native regressions consume supplied
names and preserve raw identity when display names collide.

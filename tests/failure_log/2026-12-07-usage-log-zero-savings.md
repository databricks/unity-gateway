- date: 2026-12-07
- test: `tests/test_smart_routing_savings.py::test_unrouted_children_never_use_a_main_model_baseline`
- kind: change detector
- PR: #2198

The request log now includes priced work even when no model changed. The test
expected the whole report to be absent. It now requires zero savings in the
report and still requires the existing savings-only reader to return no estimate,
so an unrouted child cannot claim savings against the main model.

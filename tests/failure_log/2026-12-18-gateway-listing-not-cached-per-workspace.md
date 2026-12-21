- date: 2026-12-18
- test: `tests/test_databricks.py::TestDiscoverModelServices::test_forbidden_listing_falls_back_to_gateway_model_listing`
- kind: change detector
- PR: #2530

The test asserted that a listing recovered through Unity Gateway lands in the per-workspace
model-services memo. That listing is specific to the token that UC refused, so a later
credential for the same workspace with UC access would have inherited the restricted list.
The memo now skips gateway results, which stay memoized per workspace and token, and the test
asserts the per-workspace memo stays empty.

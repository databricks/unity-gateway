- date: 2026-12-15
- test: `tests/test_smart_router_feedback.py::test_unavailable_native_collection_does_not_block_routing_off`
- kind: caught regression
- PR: #2289

A missing Isaac executable suppressed capture without a debug diagnostic. Setup
exceptions now retain their traceback at debug level while off still succeeds
without starting an upload.

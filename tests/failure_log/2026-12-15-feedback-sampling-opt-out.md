- date: 2026-12-15
- test: `tests/test_smart_router_feedback.py::test_native_boolean_opt_out_prevents_collection`
- kind: caught regression
- PR: #2289

Textual opt-outs (`true`, `yes`, `on`, and whitespace-padded uppercase values)
still dispatched automatic capture. Both native handoffs now use their existing
boolean parsers; Python and native Claude cases verify no capture dispatch.

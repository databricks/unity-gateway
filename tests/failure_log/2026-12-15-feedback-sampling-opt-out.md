- date: 2026-12-15
- test: `tests/test_smart_router_feedback.py::test_native_prompt_exemptions_preserve_collection_permissions`
- kind: caught regression
- PR: #2289

Textual opt-outs (`true`, `yes`, `on`, and whitespace-padded uppercase values)
still dispatched automatic capture. Both native handoffs now use their existing
boolean parsers. Parser tests cover spelling variants; a normalized opt-out through
each native command path verifies no capture dispatch.

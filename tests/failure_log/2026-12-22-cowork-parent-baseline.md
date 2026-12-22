- date: 2026-12-22
- test: `tests/native_claude/test_cowork_display.py::test_native_cowork_toggles_attribute_messages_requests`
- kind: caught regression
- PR: #2476

A routed child without a recorded main step lacked a baseline despite the native spawn event identifying its parent model. Capture that model at launch as a fallback. The native journey covers child attribution after a parent step; the missing-parent fallback no longer has a dedicated test.

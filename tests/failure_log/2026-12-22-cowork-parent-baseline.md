- date: 2026-12-22
- test: `tests/native_claude/cowork_display_tests/display.test.ts::routed child falls back to the native parent model before a parent step`
- kind: caught regression
- PR: #2476

A routed child without a recorded main step lacked a baseline despite the native spawn event identifying its parent model. Capture that model at launch as a fallback.

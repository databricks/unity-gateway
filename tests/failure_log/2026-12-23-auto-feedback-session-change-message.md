- date: 2026-12-23
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::a session change during Auto feedback preparation says the report ended`
- kind: caught regression
- PR: #2484

On `e124e7eb`, a session change while the `/model` turn-off form looked up its
target ended the report silently: session cleanup dropped the routing-off request
first, so its generic failure was discarded and no toast appeared. Session changes
now raise a typed error that both paths map to the session-changed message, which
the `/model` path shows even after cleanup.

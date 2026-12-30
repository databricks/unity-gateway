- date: 2026-12-30
- test: `tests/test_smart_router.py::test_failed_root_write_returns_nonzero`
- kind: test bug
- PR: #2683

Calling the real hook entry point adopted its synthetic Claude session ID in the
test worker's environment. The fixture did not own that key, so teardown detected
a leak and later tests inherited it. Register the key on the existing monkeypatch
stack before the call so teardown restores its original absent or set state.
The injected write failure and exact nonzero-status assertion remain unchanged.

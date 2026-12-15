- date: 2026-12-15
- test: `tests/test_smart_router.py::test_unchanged_session_controls_need_only_read_access[partial-disabled]`
- kind: caught regression
- PR: [#2289](https://github.com/databricks/unity-gateway/pull/2289)

An already-off session storing only its routing flags tried to open a writer lock and failed in a read-only sandbox. Native off now returns after reading an already-disabled state. Actual changes still recheck under the lock, and the generic control setter retains its write behavior.

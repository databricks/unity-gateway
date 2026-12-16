- date: 2026-12-15
- test: `tests/test_smart_router.py::test_unchanged_session_controls_need_only_read_access`
- kind: caught regression
- PR: #2289

Unchanged controls tried to open the writer lock, so a read-only sandbox rejected
an already-on or already-off result. Read and return unchanged state before opening
the lock; actual changes still re-read under the lock. The regression covers both
states and verifies that write-denied changes still fail without altering controls.

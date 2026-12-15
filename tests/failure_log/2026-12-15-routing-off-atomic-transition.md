- date: 2026-12-15
- test: `tests/test_smart_router.py::test_overlapping_session_writers_confirm_one_change`
- kind: caught regression
- PR: #2289

A competing process replaced session controls while another writer was paused before
replacement. Both could claim the transition. The shared writer now locks the
read/compare/replace operation; native off confirms capture from its structured result.
Separate reproduction also showed that narrow or quiet CLI output could hide a real
transition. The native acknowledgement no longer depends on human-readable CLI output.

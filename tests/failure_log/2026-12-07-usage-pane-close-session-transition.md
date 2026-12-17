- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: caught regression
- PR: #2206

The clear and resume checks held the native Usage pane's close operation open.
Both session transitions waited for that optional close, delaying the next prompt.
The session-end hook now starts the close without awaiting it, while retaining
the existing usage flush and stale-estimate suppression. Both checks failed on
Claude 2.1.337 before the fix.

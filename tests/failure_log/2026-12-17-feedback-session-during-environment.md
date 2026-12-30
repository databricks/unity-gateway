- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

A session change while the session ID read was pending sent the old task under the new session. The native component case failed on the preceding source. Recheck the session epoch after environment preparation before dispatching feedback. The component controls the delayed session read; it does not establish live reachability of that timing.

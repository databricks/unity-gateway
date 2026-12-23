- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

A target inspection completing after session end restored the old task over a newer prompt. The delayed-process component case selects the old task on the preceding source. Discard inspection results from an ended session. Native UI reachability of this timing remains unverified; the test controls only the external process completion.

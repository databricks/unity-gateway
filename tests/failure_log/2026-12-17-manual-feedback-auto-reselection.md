- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[auto-validation.test.ts]`
- kind: caught regression
- PR: #2484

Opening Auto controls or reselecting Auto cleared a placed manual report's target, so submission reported a later task. Preserve placed manual reports based on their active flow, including a report reusing an Auto-origin target. The component regressions cover /auto, /model auto and native Auto confirmation, requiring the original outgoing target and no routing-disable attempt.

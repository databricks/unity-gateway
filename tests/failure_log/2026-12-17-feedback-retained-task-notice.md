- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

An empty-form retry correctly retained an earlier task but did not identify it to the user. Show the retained task and its available prompt preview, with a Cancel instruction for selecting the latest task. Submission still ends the pending report, including text-only Other feedback.

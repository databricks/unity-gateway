- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a session change while preparing the environment cannot upload the old task`
- kind: caught regression
- PR: #2484

A session change during environment preparation returned generic retry guidance. Preparation now reports that the old report ended without an upload. The controlled environment gate still verifies that the old task is never submitted and a new report selects its own task.

Observed on Claude Code 2.1.325 with published source `5c3c47cb16ab528f542a308706829b6db27d1990`. These component checks use controlled engine boundaries and make no model or feedback-upload requests.

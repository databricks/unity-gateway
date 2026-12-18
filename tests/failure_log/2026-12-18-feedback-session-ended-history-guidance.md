- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a target lookup finishing after session end cannot restore the old report`
- kind: caught regression
- PR: #2484

A history lookup finishing after the session ended returned generic retry guidance. The command now says that the session changed, the report ended and nothing was uploaded. The test retains the no-old-upload and successor-target assertions.

Observed on Claude Code 2.1.325 with published source `5c3c47cb16ab528f542a308706829b6db27d1990`. These component checks use controlled engine boundaries and make no model or feedback-upload requests.

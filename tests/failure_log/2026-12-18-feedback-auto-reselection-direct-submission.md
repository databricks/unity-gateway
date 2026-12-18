- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::Auto reselection preserves direct-text feedback during target lookup`
- kind: caught regression
- PR: #2484

Selecting Auto while direct-text manual feedback was preparing discarded the request and allowed a replacement command to take its place. Auto controls now preserve submitted manual reports. The deferred-history case checks that the original submission stays busy, uploads its original task, leaves routing unchanged and releases state for a later report. This changes the previous cancellation contract to preserve the requested manual submission.

Observed on Claude Code 2.1.325 with published source `5c3c47cb16ab528f542a308706829b6db27d1990`. These component checks use controlled engine boundaries and make no model or feedback-upload requests.

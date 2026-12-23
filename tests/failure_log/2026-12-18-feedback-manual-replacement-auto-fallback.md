- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::manual replacement of a placed Auto report releases failed-validation fallback`
- kind: caught regression
- PR: #2484

Replacing a placed Auto turn-off report with manual feedback left the turn-off request pending. Failed validation then disabled routing but kept deferring its fallback while the replaced report owned the turn-off request. Manual replacement now releases that request before resetting the form mode. The registered-handler case delivers failed validation and the old pane close, checks fallback to the configured main model, and submits the surviving manual report for its original task without another routing change.

Observed on Claude Code 2.1.325 with published source `5c3c47cb16ab528f542a308706829b6db27d1990`. These component checks use controlled engine boundaries and make no model or feedback-upload requests.

- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a form finishing opening after session end is closed before a new report`
- kind: caught regression
- PR: #2484

A form placed after the session ended closed correctly but told the user to retry the old report. The command now reports that the session changed and the report ended without an upload. The shared placement gate preserves assertions for pane cleanup, no old upload and the successor target.

Observed on Claude Code 2.1.325 with published source `5c3c47cb16ab528f542a308706829b6db27d1990`. These component checks use controlled engine boundaries and make no model or feedback-upload requests.

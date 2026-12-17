- date: 2026-12-17
- test: `smart-router-debug.test.ts` empty-session capture
- kind: caught regression
- PR: #1982

The debug pane sent a synthetic task ID for an empty session. Isaac already defines a missing turn ID as a metadata-only debug capture, with no task lookup. Use that contract and show No prior task in Details. The component case fails before the fix and checks the outgoing native identity arguments; the companion client has separate missing-turn coverage.

- date: 2026-12-07
- test: `tests/native_claude/mod_tests/savings.test.ts` — `/usage keeps a full request log inside a bounded scrollable pane`
- kind: caught regression
- PR: #2198

The request log asked for five display rows per response even when using its compact
table. A full history requested more than 1,000 rows. The pane now caps its requested
height and leaves all responses available to native scrolling. The regression checks
that the viewport is smaller than the full history and that every response is retained.

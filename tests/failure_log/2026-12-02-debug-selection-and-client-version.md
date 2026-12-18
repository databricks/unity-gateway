- date: 2026-12-02
- test: `smart-router-debug.test.ts` early cancellation and unsupported Isaac cases
- kind: caught regression
- PR: #1982

Closing during task selection lost a question supplied with the slash command. An Isaac build without debug support showed only a generic capture failure. The native component cases fail before the fixes and now check that the unsent question remains available and that an unsupported client gets an actionable explanation without inference.

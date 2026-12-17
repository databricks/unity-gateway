- date: 2026-12-17
- test: `smart-router-debug.test.ts` unsupported Isaac capture actions
- kind: caught regression
- PR: #1982

An Isaac build without `--debug-start` offered a capture retry that could not succeed on that build. Hide that action while keeping the feedback fallback and New investigation action. The existing unsupported-client case now checks the available actions and absence of further capture or inference.

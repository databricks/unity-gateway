- date: 2026-12-07
- test: `tests/native_claude/mod_tests/savings.test.ts` — `/usage keeps a full request log inside a bounded scrollable pane`
- kind: test bug
- PR: #2198

Review found that a model-name substring could match another request's name, so
the history test could miss a dropped row. The assertion now matches each whole
model-name string. No product behavior changed.

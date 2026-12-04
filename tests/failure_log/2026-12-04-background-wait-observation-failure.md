- date: 2026-12-04
- test: `tests/native_claude/mod_tests/background-wait.test.ts`
- kind: caught regression
- PR: #2037

Failed agent lookup or inspection abort cleared the inspection guard along with
the observer. A queued inspection or later step could then reach the provider
without its bound. Stop observation separately from clearing turn ownership,
retain the queued prompt's provenance, and suppress remaining inspection steps.
The strengthened cases failed before the fix; ordinary later turns still run.

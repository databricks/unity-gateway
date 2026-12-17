- date: 2026-12-17
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` — `reselecting Auto through /auto abandons a pending history lookup` and the `/model` case
- kind: caught regression
- PR: #2484

A history lookup that completed after Auto reselection restored the abandoned task.
The next report for task B was submitted with `history-task-a` in both component cases.
Auto abandonment now invalidates the pending form request as well as its target,
while preserving placed manual reports. The checks control history completion at
the process boundary; they make no model calls or feedback submissions.

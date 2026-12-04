- date: 2026-12-03
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — a stalled inspection has a finite wall-clock bound; colliding inspection cutoffs keep healthy children waiting beyond ten minutes (both orderings)
- kind: caught regression
- PR: #2037

On Claude 2.1.325, the strengthened cases observed two aborts when the step and
clock cutoffs overlapped, and a forwarded model step after the clock cutoff.
Claim the abort before awaiting it, retain the inspection until turn completion,
and suppress all subsequent inspection steps. Both collision orderings now pass
with a delayed abort, delayed completion and a host boundary that rejects repeated
aborts. Healthy child progress still extends the ceiling beyond ten minutes.

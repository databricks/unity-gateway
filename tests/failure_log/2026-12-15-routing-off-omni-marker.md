- date: 2026-12-15
- test: `tests/native_claude/mod_tests/register.test.ts` — concurrent off then off --feedback-collected in omni preserves the feedback marker
- kind: caught regression
- PR: #2289

An overlapping Omni command lost its already-collected marker when it joined a
pending plain off, committing an extra observation. The shared operation now
retains the marker and checks it before confirmation. Both arrival orders, direct
launches and a subsequent independent transition are covered.

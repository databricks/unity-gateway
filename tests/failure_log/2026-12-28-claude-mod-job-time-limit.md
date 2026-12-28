- date: 2026-12-28
- test: `Claude mod · 2.1.325` CI job
- kind: test bug
- PR: #PRNUM

All 118 tests passed, but they took 370.6 s against a 370 s limit. The tests are limited by CPU, and
hosted runners differ in speed: 30 recent jobs took 237 to 371 s. Each Claude Code version's tests now
run as two jobs of 59 tests. In three measured runs, the slowest took 177 s.

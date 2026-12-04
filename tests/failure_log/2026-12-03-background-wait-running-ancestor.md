- date: 2026-12-03
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — a waiting child follows its descendant while running ancestors retain their deadlines
- kind: caught regression
- PR: #2037

The strengthened native component case on Claude 2.1.325 kept the ceiling at
600,000 ms even though a running ancestor's Bash deadline required more than
770,000 ms. Every ancestor was excluded from the deadline calculation. Only a
waiting ancestor may defer to its active descendants; running ancestors retain
their own deadlines. The case now passes while still inspecting the stalled
descendant and preserving coverage for a waiting ancestor's active child.

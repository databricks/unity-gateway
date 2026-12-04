- date: 2026-12-03
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — background supervision respects host version 2.1.330-beta
- kind: caught regression
- PR: #2037

Converting a suffixed patch version with `Number` produced NaN and silently disabled
the opt-in supervisor on a supported host. Parse the numeric components with an
explicit decimal radix. Coverage includes older hosts, the exact 2.1.325 boundary,
suffixes on either side of it, and later minor and major versions.

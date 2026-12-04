- date: 2026-12-04
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — `background supervision respects host version 2.1.325-beta`
- kind: caught regression
- PR: #2037

Parsing the numeric patch admitted a prerelease below the minimum supported
release. Exclude prereleases of 2.1.325 while retaining later prereleases and
stable releases with build metadata.

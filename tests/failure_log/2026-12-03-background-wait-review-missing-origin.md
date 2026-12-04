- date: 2026-12-03
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — inspection text without an origin never acquires the automatic turn limit
- kind: caught regression
- PR: #2037

An append without origin threw while updating inspection admission. The native
engine skipped the hook, retaining admission from an earlier plugin append and
incorrectly applying the inspection limit to the later prompt. Guard the absent
origin so admission is cleared and the ordinary prompt remains unrestricted.

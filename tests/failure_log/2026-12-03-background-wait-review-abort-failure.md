- date: 2026-12-03
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — an abort failure at the step budget keeps the watchdog finite without failing the step
- kind: caught regression
- PR: #2037

A rejected host abort escaped the step hook. Claude's mod engine skipped the failed
hook and forwarded a third model request. The step-budget path now resets supervision
on that failure and returns without forwarding. The native cases also check the
wall-clock cutoff, the retained finite ceiling, and clear-time restoration.

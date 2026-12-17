- date: 2026-12-08
- test: `tests/native_claude/mod_tests/savings.test.ts` — untimed requests cannot prevent new responses from entering the history
- kind: caught regression
- PR: #2206

A full history of requests without timestamps caused every new timed response
to be evicted. Evict untimed rows first so the log keeps updating without reducing
the cumulative token totals.

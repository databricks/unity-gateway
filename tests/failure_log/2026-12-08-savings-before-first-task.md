- date: 2026-12-08
- test: `tests/native_claude/mod_tests/savings.test.ts` - `/smart-router usage opens before the first task and updates after it completes`
- kind: caught regression
- PR: #2237

A fresh Claude session with savings enabled returned an unavailable-estimate message
instead of opening the usage pane. Reproduced in Claude 2.1.337's native component
runtime before the fix. The command now opens for an active accounting session;
the pane explains the empty state and populates after pricing a completed response.
Missing, incomplete and stale data still cannot display dollar amounts. This test
does not establish live gateway or terminal coverage.

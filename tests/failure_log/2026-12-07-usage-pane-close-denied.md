- date: 2026-12-07
- test: `tests/native_claude/mod_tests/savings.test.ts` - `/usage opens native usage even if closing its pane is denied`
- kind: caught regression
- PR: #2198

The native fixture reproduced a rejected `ui.close` preventing the button from
opening Claude's Usage screen. Catch the optional close failure and still run the
native command. The regression checks that native usage remains reachable.

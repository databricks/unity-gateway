- date: 2026-12-17
- test: `tests/native_claude/recipe_mod_tests/register.test.ts::a legacy holder handles cowork`
- kind: test bug
- PR: #2470

Both native clients failed because the driver lacked `$.env.set`; the test invokes the captured hook with a fake engine.

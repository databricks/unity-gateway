- date: 2026-12-29
- test: `tests/native_claude/recipe_mod_tests/register.test.ts` managed Claude restores Isaac launch attribution after a settings reload
- kind: caught regression
- PR: pending

The managed recipe plugin kept only the static request tags. It now merges launch attribution at session start and after settings reloads.

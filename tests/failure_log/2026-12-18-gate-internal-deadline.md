- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2554

A waiter without a caller deadline could wait forever behind an unprepared writer; the gate now supplies a protected deadline.

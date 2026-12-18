- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

Legacy classification removed a caller-owned recipe. It now removes only a recipe in an unchanged body written by UG; concurrency cases distinguish caller-owned and UG-written bodies.

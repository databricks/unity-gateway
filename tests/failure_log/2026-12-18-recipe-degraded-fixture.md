- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_native_wire[overlap]`
- kind: test bug
- PR: #2470

The fixture first used two modules, then duplicate unfiltered hooks. One module with matched hooks now wraps the real recipe registration.

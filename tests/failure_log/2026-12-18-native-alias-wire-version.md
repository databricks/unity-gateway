- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_native_wire[uc]`
- kind: test bug
- PR: #2470

The fixture expected the rewritten alias to resolve on both clients; 2.1.290 sends the alias and 2.1.325 resolves it.

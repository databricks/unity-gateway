- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_native_wire`
- kind: test bug
- PR: #2470

The managed-policy tests ran in a CI lane that did not provision the required sandbox. The existing managed-test guard now reads the lane setting.

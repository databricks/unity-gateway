- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_native_wire[alias-uc]`, `test_recipe_native_wire[alias-v2]`
- kind: caught regression
- PR: #2470

An ungated alias let a legacy peer strip its body before capture. Uncertain writers now share the gate.

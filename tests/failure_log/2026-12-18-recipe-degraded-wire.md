- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_native_wire`
- kind: caught regression
- PR: #2470

The degraded gate omitted a UC child's recipe. It now writes the unclassified main-compatible body and warns.

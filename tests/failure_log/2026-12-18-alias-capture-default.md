- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

With no configured family default, the native client resolved a bare alias to a stock model ID, so the dispatch matcher never released the holder. Matching now recognizes that family in stock Claude model IDs.

- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2563

An empty provider header consumed the next CRLF-separated header as its value. Provider parsing now stays within one header line.

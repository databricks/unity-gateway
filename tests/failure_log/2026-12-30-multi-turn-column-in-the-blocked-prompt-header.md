- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_a_blocked_prompt_summary_has_its_own_column`
- kind: change detector
- PR: #2847

The test matched the whole summary header. The table now has a Multi-turn column after Tool call, so the header names it.

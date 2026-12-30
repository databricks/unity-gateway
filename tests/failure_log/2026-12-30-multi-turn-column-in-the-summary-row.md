- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_summary_keeps_a_multi_line_error_in_one_table_cell`
- kind: change detector
- PR: #2847

The test matched the whole summary row. The table now has a Multi-turn column for the new check, so the row has one more cell and the test expects it.

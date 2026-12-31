- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_summary_keeps_a_multi_line_error_in_one_table_cell`
- kind: change detector
- PR: structured output check

The summary table has a new "Structured output" column after "Image tool result". The expected row gets one more `NOT RUN` cell for it, since this test does not run the structured check.

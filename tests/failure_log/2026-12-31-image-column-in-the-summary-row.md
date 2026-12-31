- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_summary_keeps_a_multi_line_error_in_one_table_cell`
- kind: change detector
- PR: image tool result check

The summary table has a new "Image tool result" column after "Multi-turn". The expected row gets one more `NOT RUN` cell for it, since this test does not run the image check.

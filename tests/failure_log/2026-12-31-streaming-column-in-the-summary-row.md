- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_summary_keeps_a_multi_line_error_in_one_table_cell`
- kind: change detector
- PR: streaming check

The summary row gained a Streaming cell, NOT RUN for a row that never ran it. The check is new, so the expected table changed with it.

- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_the_test_server_logs_whether_each_call_fits_the_schema`
- kind: change detector
- PR: #2847

The test matched the exact tools/list names. The server now also lists next_clue for multi_turn, so the test expects it.

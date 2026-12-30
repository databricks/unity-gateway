- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_the_test_server_logs_whether_each_call_fits_the_schema`
- kind: change detector
- PR: pending

The test expected the server's tool list to name three tools. It now names `get_part` too, which the
Codex multi_turn flow calls for its parallel-call turn. No product behavior changed; the test's list
was updated.

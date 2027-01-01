- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_the_test_server_logs_whether_each_call_fits_the_schema`
- kind: change detector
- PR: #2851

The test server now advertises a `get_image` tool, so the expected tool list gained that entry, and two cases were added for its schema check: no arguments is valid, and any argument is logged as not fitting the schema. The valid `get_image` case needs a picture to serve, so the test starts the server with `--image`. It still requires the same valid and invalid entries as before.

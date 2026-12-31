- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_the_test_server_logs_whether_each_call_fits_the_schema`
- kind: change detector
- PR: #2853

The test server now stores the get_image picture masked with a key and serves it only with that key. The get_image case wrote a plain PNG and passed no key, so the server had no picture and refused the call. The test now writes the picture masked and passes `--image-key`.

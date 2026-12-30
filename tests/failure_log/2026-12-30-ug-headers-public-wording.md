- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_ug_headers_inputs_warn_against_credentials`
- kind: change detector
- PR: #2811

The test matched the exact words of the `ug_headers` input's warning. The description now says up
front that the value is public, because dispatch inputs show in the run's event, so the test
matches the new wording.

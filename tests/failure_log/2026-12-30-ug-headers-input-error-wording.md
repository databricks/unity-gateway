- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_ug_headers_input_needs_a_valid_header`
- kind: change detector
- PR: #2799

The test matched the exact message for a `ug_headers` input with no valid line. The runner now
refuses an input with any bad line and says how many, so the message changed; the test now matches
the count it reports.

- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_shared_job_uploads_results_even_after_a_failure`
- kind: change detector
- PR: #2862

The test pinned the artifact name's expression, which only knew `external-`. A `location` run now uploads under `<harness>-location-model-compatibility`, so the expected expression includes that branch.

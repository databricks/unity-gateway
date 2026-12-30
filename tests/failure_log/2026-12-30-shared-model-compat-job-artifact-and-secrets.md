- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_shared_job_uploads_results_even_after_a_failure`
- kind: change detector
- PR: #2799

The test pins the shared job's exact artifact name and secret set. The new `target` input adds a
`staging-` part to a staging run's artifact name and the `staging` environment's client secret, so
the expected name and set were extended to match. Prod runs keep the same artifact name.

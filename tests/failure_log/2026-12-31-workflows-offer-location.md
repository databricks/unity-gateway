- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_workflows_offer_every_listed_provider`
- kind: change detector
- PR: #2862

The test pinned the `provider` choices to `databricks`, `external` and the listed providers. Copilot's workflow now also offers `location` for model-location runs, so the test expects it for every harness whose spec turns on `model_location`.

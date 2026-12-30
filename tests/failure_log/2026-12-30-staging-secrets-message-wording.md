- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_a_staging_run_without_its_secrets_stops_instead_of_testing_prod`
- kind: change detector
- PR: #2799

The test matched the setup error's exact list of the staging variables and secret. The workspace
and client id became secrets, because Actions prints variables in public logs, so the message now
names three secrets and the test matches its new start.

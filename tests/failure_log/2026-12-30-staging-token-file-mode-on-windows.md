- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_a_staging_token_is_replaced_before_it_expires`
- kind: test bug
- PR: #2799

The test checked that the token file is mode `0600`, but Windows reports `0666` for every file, so
it failed on the Windows unit shard. It now checks the mode only where the OS reports it.

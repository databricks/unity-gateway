- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_the_daily_external_round_starts_every_harness_that_takes_a_provider`
- kind: test bug
- PR: #2799

The test is skipped only when `jq` is missing, but it ran the round's script with `PATH` limited to
`/usr/bin:/bin`, so it failed on a machine whose `jq` lives elsewhere. It now adds the directory
where it found `jq`.

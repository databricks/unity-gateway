- date: 2026-12-31
- test: `Unit tests · Linux · 12/24` in run `53005680917`
- kind: test bug
- PR: #2861

All 1,243 executed tests passed (six skipped) in both attempts on #2860, which touches
none of the shard's files, but the shard exceeded its 110s run budget (55s, doubled for
two cheap reruns) at 123.258s and 118.96s. Main's own shard 12 (run `53006070685`) took
120.00s. Its JUnit shows the reruns cost 0.09s and 0.56s; the time was base work, 297s
of the shard's 373s summed case time in `tests/test_model_tests_runner.py`, which had
no entry in `tests/unit_test_times.json` on either OS, so the planner weighted it at 1s
and placed all of it in one shard. Several other files had drifted the same way.
Replaced `tests/unit_test_times.json` with that run's validated `unit-test-times`
artifact, unchanged. Scored with the measured times, the largest Linux shard drops from
366s to 78.8s summed and the largest Windows shard is 43.0s. Budgets, shard counts and
tests are unchanged.

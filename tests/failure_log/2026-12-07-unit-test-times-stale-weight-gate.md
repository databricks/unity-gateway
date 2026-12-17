- date: 2026-12-07
- test: `scripts/unit_test_times.py` (CI job `Unit test times`)
- kind: change detector
- PR: #2194

The drift guard added in #1984 failed the required `Unit test times` job whenever a test
file collected more than ten cases than its recorded weight in
`tests/unit_test_times.json`, so every PR adding tests to a drifted file blocked at the
last required step across many PR and merge-queue runs in the last 48 hours. Weights only
skew shard balancing; the same job's coverage audit already fails on lost or repeated
tests, so the check was pinning the weights file's state, and correct test additions broke
it. The condition now prints a `::warning::` naming the file, the recorded and measured
counts, and the refresh path, and the job exits 0; all coverage failures stay fatal.
